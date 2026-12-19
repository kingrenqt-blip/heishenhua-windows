import contextvars
import json
import os
import random
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

from . import act, capture, ledgerdb, logsync, ocr, safety, stats, zhaixing

# 停止信号：run_loop 线程内部设上自己的 stop_event，查询等待/任务入口随时检查，
# 页面点「停止定时循环」后 1 秒内生效（不再等当前任务跑完 + 一轮 sleep）。
# 网页上手动「立即执行」不在 run_loop 线程里，读不到这个事件，不受影响。
_stop_ctx = contextvars.ContextVar("sched_stop", default=None)

# 当前任务（2026-11-28）：任务可以配自己的目标群（如乱斗必须在「百级群」），
# routine 内部每发一条都要重新校验/切群，靠这个上下文把任务带进 _guard_chat，
# 不用把 task 一路当参数传下去（几十个发送点）。
_task_group_ctx = contextvars.ContextVar("sched_task_group", default=None)
# 世界boss轮次标志（用户 2026-12-14）：轮次内禁止 180 秒沉默自动切群。
# 实测 12:24 切回 boss 群仅 5 秒就被旧沉默计时切走，技能全打到别的群。
_worldboss_round_ctx = contextvars.ContextVar("worldboss_round", default=False)
# 秘境赶路插的一轮（用户 2026-12-16）：为 True 时该轮世界boss 跳过状态探测/查询的
# 等待，直接连发技能。由 _worldboss_bg 按 reason 含「赶路」设置，仅作用于这一轮。
_worldboss_travel_ctx = contextvars.ContextVar("worldboss_travel", default=False)

# 世界boss 一轮要几分钟，放独立线程跑（run_loop 派发后不等待），
# 同一时间只允许一个实例在跑，防止上一个还没结束下一轮又叠上去
_bg_lock = threading.Lock()
_bg_inflight = set()
# 从摘星任务派发（首次「今日摘星」查询之前）到整轮收尾都置位；世界boss 在
# prepare/切群之前和技能连发之前都检查，避免与摘星抢共用技能冷却。
_zhaixing_task_running = threading.Event()

# 秘境赶路等待时「插一轮世界boss」的请求标志（用户 2026-11-23）：
# 秘境发完「前往#N」后要睡 3~6 分钟，这段时间原本空等。秘境线程只置这个标志，
# 由 run_loop 下一 tick 消费、走和定时调度完全相同的后台线程（同一 State、
# 同一 _bg_inflight 去重），既不另起 State 覆盖状态，也不会和定时调度叠成两轮。
_boss_request = 0.0
_boss_request_lock = threading.Lock()


def request_worldboss_from_mission(reason="mission-travel"):
    """秘境赶路时调用：请调度器下一 tick 强制跑一轮世界boss。

    只置标志、不发指令、不碰发送锁；run_loop 消费时若 boss 正在跑或任务被
    停用/不在，会照常跳过，不会造成并发两轮。
    """
    global _boss_request
    with _boss_request_lock:
        _boss_request = time.time()
    return True


def _take_worldboss_request(now=None):
    """run_loop 消费一次赶路 boss 请求；返回 True 表示本 tick 要强制跑一轮。

    请求带 120 秒时效（赶路睡眠通常 3~6 分钟，请求发出后调度器 20 秒一 tick，
    足够及时消费）；超时作废，避免秘境停了以后隔很久还补打。
    """
    global _boss_request
    now = time.time() if now is None else now
    with _boss_request_lock:
        at = _boss_request
        _boss_request = 0.0
    return bool(at) and (now - at) <= 120.0


# 全局停止信号（2026-11-26 用户：「两端控制台点停止都不起作用」）：
# 旧的停止只写进程内 Event，页面请求落在哪个进程就只停哪个进程，同机残留实例
# 和停止前已派发的后台线程都收不到，照样操作微信。这里加一份磁盘广播：停止时
# epoch+1 / active=true，所有线程发指令前对照自己启动时的 epoch，发现更新立即
# 退场。跨实例可见，且不依赖 HTTP 落在哪个进程。
STOP_SIGNAL_FILE = "stop_signal.json"
_NO_STOP_SIGNAL = {"epoch": 0, "active": False, "at": "", "by": ""}
_stop_signal_lock = threading.Lock()
_stop_signal_cache = {}          # (path, mtime_ns, size) -> dict，跨进程写入靠 mtime 察觉
_stop_cfg_ctx = contextvars.ContextVar("sched_stop_cfg", default=None)


def _stop_signal_path(cfg):
    return os.path.join(cfg.state_dir, STOP_SIGNAL_FILE)


def read_stop_signal(cfg):
    """读磁盘停止信号；缺失/损坏按「无信号」处理，不让停用坏文件拖垮调度。"""
    path = _stop_signal_path(cfg)
    try:
        stat = os.stat(path)
    except OSError:
        return _NO_STOP_SIGNAL
    key = (path, stat.st_mtime_ns, stat.st_size)
    hit = _stop_signal_cache.get(key)
    if hit is not None:
        return hit
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        out = {"epoch": int(raw.get("epoch") or 0),
               "active": bool(raw.get("active")),
               "at": str(raw.get("at") or ""),
               "by": str(raw.get("by") or "")}
    except (OSError, ValueError, TypeError):
        out = _NO_STOP_SIGNAL
    _stop_signal_cache.clear()
    _stop_signal_cache[key] = out
    return out


def request_global_stop(cfg, by=""):
    """控制台点停止：广播 epoch+1 / active=true。

    直写文件而不是 os.replace——沙箱会拦双路径原子替换，直写在本机与 VM 都可用。
    """
    with _stop_signal_lock:
        sig = read_stop_signal(cfg)
        out = {"epoch": sig["epoch"] + 1, "active": True,
               "at": datetime.now().isoformat(timespec="seconds"),
               "by": str(by or "")}
        path = _stop_signal_path(cfg)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(out, fh, ensure_ascii=False)
        except OSError as exc:
            record(cfg, "stop_signal_error", why="%s: %s" % (type(exc).__name__, exc))
        return out


def current_stop_epoch(cfg):
    return read_stop_signal(cfg)["epoch"]


def global_stopped(cfg, since_epoch=None):
    """since_epoch 之后是否出现过停止广播。

    None/0 表示只看 active（页面状态展示用）；线程传自己启动时的 epoch，
    这样「停止→立刻启动」新线程不会被上一轮的标志挡住。
    """
    sig = read_stop_signal(cfg)
    if not sig["active"]:
        return False
    return sig["epoch"] > int(since_epoch or 0)


def _stopped():
    ev = _stop_ctx.get()
    if ev is not None and ev.is_set():
        return True
    cfg = _stop_cfg_ctx.get()
    if cfg is not None:
        try:
            return global_stopped(cfg, getattr(cfg, "_stop_epoch", 0))
        except Exception:            # 配置精简/状态目录不可读时按无广播处理
            return False
    return False


def _safe_print(text):
    """控制台输出（2026-12-07 日志修复）：Windows 中文控制台是 GBK，游戏回复里的
    ¥ 等字符曾让 print 抛 UnicodeEncodeError，run_loop 直接 sched_crash 停摆。
    编码不了的字符降级为 ?，绝不因为打印中断调度。"""
    try:
        print(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(str(text).encode(enc, "replace").decode(enc, "replace"))


def record(cfg, event, **fields):
    day = datetime.now().strftime("%Y%m%d")
    log_dir = os.path.join(cfg.state_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    row = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event}
    row.update(fields)
    with open(os.path.join(log_dir, day + ".jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def record_liujie(cfg, **fields):
    """六界争霸专项台账：应援、榜单原文、每轮第一名。

    本地 .wxmacro/liujie.jsonl 照旧写（离线可读、旧脚本/测试依赖它）。
    2026-12-13 起没有共享数据库：ledgerdb.append 只接任务心跳，这里传进来的
    不是 task，直接返回 False，不抛异常、不影响发送。
    """
    row = {"ts": datetime.now().isoformat(timespec="seconds")}
    row.update(fields)
    with open(os.path.join(cfg.state_dir, "liujie.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    ledgerdb.append(cfg, "liujie", row)
    return row


def record_ledger(cfg, ledger, **fields):
    """黑市/阵法等专项台账：.wxmacro/<ledger>.jsonl（只写本机）。"""
    os.makedirs(cfg.state_dir, exist_ok=True)
    row = {"ts": datetime.now().isoformat(timespec="seconds")}
    row.update(fields)
    with open(os.path.join(cfg.state_dir, ledger + ".jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    ledgerdb.append(cfg, ledger, row)
    return row


# 官方指令查询（2026-11-22）：阵营全称是「妖族 / 巫教 / 道教 / 佛教 / 神族 / 龙族」，
# 榜单与「我的阵营」回执同样写「佛教:22.53亿」「当前所属阵营:巫教」。
# 旧代码把 佛/道/巫 一律写成「X族」，发出去的「应援巫族#…」游戏不认；
# 这里同时兼容「教/族/界/阵营」，既认官方名，也认旧存档/OCR 变体。
FACTION_RE = re.compile(r"(神|佛|道|巫|妖|龙)(族|教|界|阵营)")


def parse_winner_hint(blob):
    """六界榜单的赢家启发式：取第一条带积分数字的阵营行；读不出来就 None，原文会留档。

    真实榜单写「道教:24.40亿」，是小数+单位，旧版只认 5 位连续纯数字，
    所以台账里的 winner_hint 一直是 null；这里补上小数+亿/万的写法。
    """
    for line in blob.split():
        if FACTION_RE.search(line) and re.search(r"\d{5,}|\d+\.\d+\s*[亿万]", line):
            return line
    return None


FACTION_SCORE_RE = re.compile(
    # 真实榜单（2026-11-20/21 实测）：`妖族:23.20亿 佛教:22.53亿 道教:21.87亿
    # 巫教:21.40亿 神族:20.27亿 龙族:20.27亿`。「教」是佛/道/巫的官方后缀，
    # 不是 OCR 把「族」读错（见指令查询第 2 条：应援巫教 / 应援道教 / 应援佛教）。
    # 积分是「xx.xx亿」小数带单位，旧版只认 5 位以上纯数字，导致 ranked 一直是 []。
    r"([神佛道巫妖龙])(?:族|界|阵营|教)[：:]?\s*(\d[\d,]*(?:\.\d+)?)\s*([亿万])?"
)
BOARD_HEAD_RE = re.compile(r"六界.{0,4}实时积分")
BOARD_TAIL_RE = re.compile(r"六界已结算|六界已結算|六界已结算密")


def parse_liujie_board(blob):
    """「六界榜单」→ 按积分从高到低的阵营列表（含第 1 名）。

    支持「族/界/阵营/教」后缀、「23.20亿」「2320万」「1,234,567」三种积分写法；
    回复里常混着秘境/boss 旧消息，先裁到「六界实时积分…六界已结算」这一段再去重。
    空榜（刚开的新一轮、指令没发出去）返回 []。
    """
    compact = blob.replace(" ", "")
    head = BOARD_HEAD_RE.search(compact)
    if head:
        compact = compact[head.end():]
        tail = BOARD_TAIL_RE.search(compact)
        if tail:
            compact = compact[:tail.start()]
    ranked, seen = [], set()
    for m in FACTION_SCORE_RE.finditer(compact):
        faction, raw, unit = m.group(1), m.group(2), m.group(3)
        if faction in seen:
            continue
        num = raw.replace(",", "")
        if not unit and len(num.replace(".", "")) < 5:
            continue  # 「妖族1人」这类不是积分行
        try:
            score = float(num)
        except ValueError:
            continue
        if unit == "亿":
            score *= 1e8
        elif unit == "万":
            score *= 1e4
        seen.add(faction)
        ranked.append({"faction": faction, "score": int(round(score))})
    ranked.sort(key=lambda r: -r["score"])  # 稳定排序：并列分时保留回复顺序
    return ranked


SUPPORT_BOARD_HEAD_RE = re.compile(r"六界.{0,4}实时应援")
SUPPORT_BOARD_TAIL_RE = re.compile(r"六界应援阶段|应援阶段")


def parse_support_board(blob):
    """「六界应援」→ 按实时应援金额从高到低的阵营列表（含第 1 名）。

    实测回执（2026-11-22）：`==六界实时应援==妖族:31.49亿 巫教:22.22亿
    神族:11.20亿 龙族:5.51亿 道教:5.03亿 佛教:0.60亿==六界应援阶段==`。
    OCR 常把序号/噪声读进阵营名前面（如 `y巫教`、`4龙族`、`5道教`），
    FACTION_SCORE_RE 从阵营名开始匹配，前缀噪声不影响；先裁到
    「实时应援…应援阶段」段，避免混进同一屏里的积分榜/技能消息。读不出返回 []。
    """
    compact = (blob or "").replace(" ", "")
    head = SUPPORT_BOARD_HEAD_RE.search(compact)
    if head:
        compact = compact[head.end():]
        tail = SUPPORT_BOARD_TAIL_RE.search(compact)
        if tail:
            compact = compact[:tail.start()]
    ranked, seen = [], set()
    for m in FACTION_SCORE_RE.finditer(compact):
        faction, raw, unit = m.group(1), m.group(2), m.group(3)
        if faction in seen:
            continue
        num = raw.replace(",", "")
        if not unit and len(num.replace(".", "")) < 5:
            continue  # 过滤「妖族1人」这类非金额行
        try:
            score = float(num)
        except ValueError:
            continue
        if unit == "亿":
            score *= 1e8
        elif unit == "万":
            score *= 1e4
        seen.add(faction)
        ranked.append({"faction": faction, "score": int(round(score))})
    ranked.sort(key=lambda r: -r["score"])
    return ranked


def pick_board_faction(support_ranked, winner=None, is_first=False):
    """按 2026-11-23 用户规则从「六界应援」实时榜挑应援阵营。

    - 候选固定为实时榜第 2~5 名（index 1..4），第 1 名和末尾不参与；
    - 首场（当天第一场）直接从候选随机；
    - 后续场剔除上一场「六界榜单」第一名 winner 后再随机；
    - 候选为空返回 None，让调用方回退旧策略。

    2026-11-27 修正：空白榜/全 0 榜直接判无效（返回 None）。
    每场应援刚开时「六界应援」六族都是 0.00 万（11-26 08:00、12:00 都是全 0），
    从全 0 里"随机挑第 2~5 名"等于瞎押——那两场都挑了佛教，全输。判无效后
    调用方会回退到预测打分（含日内主导），比空榜随机强得多。
    """
    valid = [r for r in (support_ranked or []) if r.get("faction") in FACTION_FULL]
    if len(valid) < 4 or sum(int(r.get("score") or 0) for r in valid) <= 0:
        return None
    candidates = [r.get("faction") for r in valid[1:5]]
    if not is_first and winner in candidates:
        candidates = [f for f in candidates if f != winner]
    return random.choice(candidates) if candidates else None


def board_first(ranked):
    """榜首 → {faction(单字), name(全名), score}；读不出返回 None。"""
    if not ranked or ranked[0].get("faction") not in FACTION_FULL:
        return None
    f = ranked[0]["faction"]
    return {"faction": f, "name": FACTION_FULL[f], "score": ranked[0].get("score")}


def board_signature(ranked):
    """榜单指纹：阵营+积分序列，用来判断是不是同一张榜单。"""
    return tuple((r.get("faction"), r.get("score")) for r in (ranked or []))


def collect_recent_board(lines, state=None):
    """从当前屏幕消息被动收集「六界榜单」（别人发的也算），不再自己发指令。

    每个群对同一指令短时间重复发会被限流不回复（用户 2026-11-24）：自己发的
    「六界榜单」可能石沉大海，但别人刚发的榜单完整留在聊天区。直接读屏幕里
    最后一张「六界实时积分…六界已结算」解析即可；和 liujie_last 指纹相同视为
    没有新榜，返回 None 让调用方仍走原「发送+读回复」路径。
    """
    if not lines:
        return None
    compact = "".join(ocr.normalize(getattr(l, "text", "")) for l in lines).replace(" ", "")
    heads = list(BOARD_HEAD_RE.finditer(compact))
    if not heads:
        return None
    found = []
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(compact)
        seg = compact[h.start():end]
        tail = BOARD_TAIL_RE.search(seg)
        if tail:
            seg = seg[:tail.start()]
        ranked = parse_liujie_board(seg)
        first = board_first(ranked)
        if ranked and first:
            found.append({"blob": seg, "ranked": ranked, "first": first})
    if not found:
        return None
    newest = found[-1]  # 屏幕自上而下由旧到新，最后一个是最新榜单
    last = (state.data.get("liujie_last") or {}).get("ranked") if state is not None else None
    if last and board_signature(last) == board_signature(newest["ranked"]):
        return None
    return newest


def _merge_ledger_rows(cfg, ledger, local_rows, event=None, db_limit=4000):
    """本地 jsonl 行去重合并（按 ts 升序）。

    2026-12-13 起没有共享库：ledgerdb.fetch 只回任务心跳，ledger 不是 task 时
    恒为空，结果就是本机文件里的行。去重仍靠 ledgerdb.row_key（ts+整行内容
    指纹），兼容历史上被合并过的重复数据。
    """
    remote = ledgerdb.fetch(cfg, ledger, event=event, limit=db_limit)
    if not remote:
        return list(local_rows)
    seen, out = set(), []
    for row in list(local_rows) + list(remote):
        if not isinstance(row, dict):
            continue
        key = ledgerdb.row_key(ledger, row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    out.sort(key=lambda r: str(r.get("ts") or ""))
    return out


def _normalize_round_row(row):
    """补齐 ranked/first（历史行没有 first 时用新解析器从 blob 重算）。"""
    ranked = row.get("ranked") or []
    if not row.get("first") or not ranked:
        ranked = parse_liujie_board(row.get("blob") or "") or ranked
        row["ranked"] = ranked
    if not row.get("first"):
        row["first"] = board_first(ranked)
        row["first_recovered"] = bool(row["first"])
    return row


def read_liujie_rounds(cfg, limit=200):
    """读争霸每场榜单存档（本机 .wxmacro/liujie.jsonl），新的在前。

    旧行没有 first 字段时，用新解析器从 blob 补算（历史记录也能在控制台看到榜首）。
    坏行跳过，文件不存在返回空。
    历史共享库时期可能存过多台各写的一份同一张榜：按「自然日+榜单指纹」再合一次，
    一张榜只出一行（保留最新 ts 那条），否则控制台会出现重复场次。
    """
    path = os.path.join(cfg.state_dir, "liujie.jsonl")
    rows = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(row, dict) and row.get("event") == "round":
                        rows.append(row)
        except OSError:
            rows = []
    rows = _merge_ledger_rows(cfg, "liujie", rows, event="round")

    out, pos = [], {}
    for row in rows:
        row = _normalize_round_row(row)
        ranked = row.get("ranked") or []
        # 同一张榜（同一天、同积分序列）只留一条；榜单读不出时按 ts 当唯一键
        key = (str(row.get("ts") or "")[:10],
               board_signature(ranked) if ranked else str(row.get("ts") or ""))
        if key in pos:
            out[pos[key]] = row
            continue
        pos[key] = len(out)
        out.append(row)
    out.reverse()
    return out[:max(0, int(limit))]


def liujie_last_winner(state, cfg=None):
    """最近一场榜单的第一名单字（神/佛/道/巫/妖/龙），读不出返回 None。

    优先 state.liujie_last_winner；兼容旧 state.liujie_last.ranked[0]；
    state 为空（服务重启/台账先于 state 写入）时，回退读 liujie.jsonl 最近一场。
    """
    data = (getattr(state, "data", None) if state is not None else None) or {}
    w = data.get("liujie_last_winner") or {}
    if w.get("faction") in FACTION_FULL:
        return w["faction"]
    ranked = (data.get("liujie_last") or {}).get("ranked") or []
    if ranked and ranked[0].get("faction") in FACTION_FULL:
        return ranked[0]["faction"]
    if cfg is not None:
        for row in read_liujie_rounds(cfg, limit=30):
            f = (row.get("first") or {}).get("faction")
            if f in FACTION_FULL:
                return f
    return None


# 官方阵营全称（指令查询 2026-11-22 第 2 条 + 榜单实测）。
# 佛/道/巫 是「教」不是「族」；这个值同时用于拼「应援X#金额」指令，写错指令直接失效。
FACTION_FULL = {"神": "神族", "佛": "佛教", "道": "道教", "巫": "巫教", "妖": "妖族", "龙": "龙族"}


def normalize_faction_name(name):
    """把历史台账/旧 state 里的「佛族/道族/巫族」统一显示成官方名；已是官方名或读不出则原样返回。"""
    if not name:
        return name
    s = str(name).strip()
    return FACTION_FULL.get(s[:1], s)


# ---- 应援选阵营策略（用户 2026-11-25：多种策略按近期胜率自动切换）----
# follow ：直接押上一场「六界榜单」第 1 名（冠军常延续 2~3 场）。
# avoid  ：旧规则，硬排除上一场第 1 名（skip_last_winner=true 的行为）。
# off    ：不做任何榜首调整，交给打分/实时榜随机。
# predict：确定性打分（夺冠热度 + 久未夺冠轮转 + 上期 2/3 名），不看榜首。
# auto   ：按台账近期胜率从策略池（follow/avoid/off/predict）择优，样本不足回退。
# 控制台可即时切换（存 state.json 的 liujie_strategy），清空则回退 config.yaml。
LIUJIE_STRATEGIES = ("follow", "avoid", "off", "predict", "auto", "adaptive", "race")
# auto / race 的参赛策略（不含外层调度策略自身）。
LIUJIE_PICK_STRATEGIES = ("follow", "avoid", "off", "predict")
LIUJIE_RACE_DEFAULT_POOL = ("predict", "follow", "off")
LIUJIE_RACE_WINDOW = 20
LIUJIE_RACE_MIN_SAMPLES = 6
LIUJIE_RACE_DEFENSES = 3
LIUJIE_RACE_AMOUNT = 1000000
# 争霸返还倍率（用户 2026-11-24 统计「赢了多少金币」）：游戏指令说明原文
# 「仅第 1 名阵营返还个人应援金币 ×5，其余名次无奖励」。config 可覆盖
# （liujie.reward_multiplier），台账 result 事件同时记 refund 与实际倍率。
LIUJIE_REFUND_X = 5.0


def _read_liujie_events(cfg):
    """读争霸全部事件行（本机 .wxmacro/liujie.jsonl）；坏行跳过。

    按行内容指纹去重，顺序按 ts 升序——策略统计/连庄判定都依赖时间顺序。
    """
    path = os.path.join(cfg.state_dir, "liujie.jsonl")
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        rows.append(row)
                except (ValueError, TypeError):
                    continue
    return _merge_ledger_rows(cfg, "liujie", rows)


def _liujie_event_strategy(row, day_strategy):
    """推断某条台账用的是哪种策略：优先 bet.effective（2026-11-27 起记录真正执行
    的打法），其次 bet.strategy / row.strategy（新台账），再按当日押注事件类型回推
    （兼容老台账没有策略字段）：
    follow_winner→follow，support_board_pick→off，peer_avoid→predict。"""
    bet = row.get("bet") or {}
    if bet.get("race_peer_avoid"):
        return None       # 对家改押只单独归档，不进入任何参赛策略胜率
    val = str(bet.get("effective") or bet.get("strategy")
              or row.get("strategy") or "").strip().lower()
    if val in LIUJIE_PICK_STRATEGIES:
        return val
    ev = row.get("event")
    if ev == "follow_winner":
        return "follow"
    if ev == "support_board_pick":
        return "off"
    if ev == "predict_pick":
        return "predict"
    if ev == "peer_avoid":
        return "predict"
    return day_strategy.get(str(row.get("ts") or "")[:10])


def liujie_outcomes(cfg):
    """按时间顺序返回 [(ts, seq, strategy, outcome)]，供胜率统计和连输判定共用。

    数据源（本机 .wxmacro/liujie.jsonl）：
      - result 事件：21 点后官方结算场，权威胜负（带 refund 口径）。
      - round 事件：白天每场榜单有押注阵营(bet.faction)与该场冠军(first.faction)，
        可直接判胜负；带 scored 的 round 已随同场 result 计分，跳过以免重复。
    策略归属：优先 bet.strategy（新台账），老台账按当天押注事件回推。
    """
    rows = _read_liujie_events(cfg)
    day_strategy = {}
    for row in rows:
        ev = row.get("event")
        day = str(row.get("ts") or "")[:10]
        if ev in ("follow_winner", "support_board_pick", "peer_avoid"):
            s = _liujie_event_strategy(row, {})
            if s and day:
                day_strategy[day] = s          # 当天多场取最后一笔押注的策略

    samples = []  # (ts, seq, strategy, outcome)
    seq = 0
    stat_keys = set(LIUJIE_PICK_STRATEGIES)
    for row in rows:
        ev = row.get("event")
        ts = str(row.get("ts") or "")
        if ev == "result":
            s = _liujie_event_strategy(row, day_strategy)
            outcome = row.get("result")
            if s in stat_keys and outcome in ("win", "lose"):
                samples.append((ts, seq, s, outcome))
                seq += 1
        elif ev == "round" and row.get("scored") not in ("win", "lose"):
            bet = row.get("bet") or {}
            first = row.get("first") or {}
            bf, ff = bet.get("faction"), first.get("faction")
            if bf in FACTION_FULL and ff in FACTION_FULL:
                s = _liujie_event_strategy(row, day_strategy)
                if s in stat_keys:
                    samples.append((ts, seq, s, "win" if bf == ff else "lose"))
                    seq += 1
    samples.sort(key=lambda x: (x[0], x[1]))
    return samples


def liujie_strategy_stats(cfg, state=None, window=None):
    """每种策略分别统计近 window 场胜负，供 auto 择优。

    返回 {strategy: {wins, losses, n, rate}}，rate 为胜率 0~1。
    """
    lj = cfg.liujie or {}
    window = int(window or lj.get("auto_window") or 20)
    stats = {s: {"wins": 0, "losses": 0, "n": 0, "rate": 0.0} for s in LIUJIE_PICK_STRATEGIES}
    samples = {s: [] for s in LIUJIE_PICK_STRATEGIES}
    for sample in liujie_outcomes(cfg):
        samples[sample[2]].append(sample)
    for s, rows in samples.items():
        for _, _, _, outcome in rows[-window:]:
            stats[s]["wins" if outcome == "win" else "losses"] += 1
            stats[s]["n"] += 1
    for d in stats.values():
        d["rate"] = round(d["wins"] * 1.0 / d["n"], 3) if d["n"] else 0.0
    return stats


def _liujie_race_samples(cfg):
    """带真实金额的每策略结算样本；对家改押不污染参赛策略成绩。"""
    rows = _read_liujie_events(cfg)
    day_strategy = {}
    for row in rows:
        ev = row.get("event")
        day = str(row.get("ts") or "")[:10]
        if ev in ("follow_winner", "support_board_pick", "peer_avoid"):
            strategy = _liujie_event_strategy(row, {})
            if strategy and day:
                day_strategy[day] = strategy

    samples = []
    seq = 0
    mult = float((cfg.liujie or {}).get("reward_multiplier") or LIUJIE_REFUND_X)
    for row in rows:
        ev = row.get("event")
        ts = str(row.get("ts") or "")
        bet = row.get("bet") or {}
        outcome = None
        if ev == "result":
            outcome = row.get("result")
        elif ev == "round" and row.get("scored") not in ("win", "lose"):
            bf, ff = bet.get("faction"), (row.get("first") or {}).get("faction")
            if bf in FACTION_FULL and ff in FACTION_FULL:
                outcome = "win" if bf == ff else "lose"
        strategy = _liujie_event_strategy(row, day_strategy)
        if (strategy not in LIUJIE_PICK_STRATEGIES or outcome not in ("win", "lose")
                or bet.get("race_peer_avoid")):
            continue
        try:
            amount = int(bet.get("amount") or row.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        try:
            refund = int(row.get("refund")) if row.get("refund") is not None else None
        except (TypeError, ValueError):
            refund = None
        if refund is None:
            refund = int(amount * mult) if outcome == "win" else 0
        samples.append((ts, seq, strategy, {"outcome": outcome, "net": refund - amount}))
        seq += 1
    samples.sort(key=lambda x: (x[0], x[1]))
    return samples


def liujie_race_stats(cfg, state=None, window=None):
    """每策略各自最近 20 场：真实胜率、平滑评分与场均净收益。"""
    del state  # 成绩只认台账，避免页面预览或内存状态虚增样本
    window = int(window or LIUJIE_RACE_WINDOW)
    stats = {s: {"wins": 0, "losses": 0, "n": 0, "rate": 0.0,
                 "score": 0.0, "net": 0, "avg_net": 0.0}
             for s in LIUJIE_PICK_STRATEGIES}
    samples = {s: [] for s in LIUJIE_PICK_STRATEGIES}
    for _, _, strategy, detail in _liujie_race_samples(cfg):
        samples[strategy].append(detail)
    for strategy, rows in samples.items():
        rows = rows[-window:]
        item = stats[strategy]
        for detail in rows:
            item["wins" if detail["outcome"] == "win" else "losses"] += 1
            item["net"] += int(detail["net"])
        item["n"] = len(rows)
        if item["n"]:
            item["rate"] = round(item["wins"] / item["n"], 4)
            item["avg_net"] = item["net"] / item["n"]
        item["score"] = (item["wins"] + 1) / (item["n"] + 6)
    return stats


def liujie_race_pool(cfg):
    raw = (cfg.liujie or {}).get("race_pool") or LIUJIE_RACE_DEFAULT_POOL
    pool = []
    for value in raw:
        strategy = str(value).strip().lower()
        if strategy in LIUJIE_PICK_STRATEGIES and strategy not in pool:
            pool.append(strategy)
    return pool or list(LIUJIE_RACE_DEFAULT_POOL)


def _liujie_race_next(pool, champion, after=None):
    if not pool:
        return None
    anchor = after if after in pool else champion
    start = pool.index(anchor) + 1 if anchor in pool else 0
    for offset in range(len(pool)):
        candidate = pool[(start + offset) % len(pool)]
        if candidate != champion:
            return candidate
    return None


def _liujie_race_initial_champion(cfg, pool):
    stats = liujie_race_stats(cfg)
    eligible = [(s, stats[s]) for s in pool if stats[s]["n"] >= LIUJIE_RACE_MIN_SAMPLES]
    if not eligible:
        return "predict" if "predict" in pool else pool[0]
    return max(eligible, key=lambda x: (
        x[1]["score"], x[1]["avg_net"], x[1]["n"], -pool.index(x[0])))[0]


def liujie_race_selection(cfg, state=None):
    """当前场参赛策略；只读状态，真实结算后 settle_liujie_race 才推进。"""
    pool = liujie_race_pool(cfg)
    data = (getattr(state, "data", None) if state is not None else None) or {}
    saved = data.get("liujie_race") or {}
    champion = saved.get("champion")
    if champion not in pool:
        champion = _liujie_race_initial_champion(cfg, pool)
        defenses = 0
    else:
        try:
            defenses = max(0, min(LIUJIE_RACE_DEFENSES, int(saved.get("defenses") or 0)))
        except (TypeError, ValueError):
            defenses = 0
    challenger = saved.get("next_challenger")
    if challenger not in pool or challenger == champion:
        challenger = _liujie_race_next(pool, champion)
    challenging = defenses >= LIUJIE_RACE_DEFENSES and challenger is not None
    return {
        "pool": pool,
        "champion": champion,
        "next_challenger": challenger,
        "defenses": defenses,
        "role": "challenger" if challenging else "champion",
        "strategy": challenger if challenging else champion,
        "cycle_position": 4 if challenging else defenses + 1,
    }


def liujie_race_can_promote(stats, challenger, champion):
    """至少 6 场，且平滑胜率、场均净收益都严格超过现任冠军。"""
    challenger_stat = stats.get(challenger) or {}
    champion_stat = stats.get(champion) or {}
    return bool(
        int(challenger_stat.get("n") or 0) >= LIUJIE_RACE_MIN_SAMPLES
        and float(challenger_stat.get("score") or 0) > float(champion_stat.get("score") or 0)
        and float(challenger_stat.get("avg_net") or 0) > float(champion_stat.get("avg_net") or 0)
    )


def settle_liujie_race(cfg, state, bet_info, outcome, now=None):
    """按一笔带 round_id 的真实结算推进 3+1；重复榜单不会重复推进。"""
    snapshot = bet_info.get("race") or {}
    strategy = snapshot.get("strategy")
    pool = liujie_race_pool(cfg)
    if strategy not in pool or outcome not in ("win", "lose"):
        return None
    now_dt = now or datetime.now()
    round_id = str(bet_info.get("round_id") or
                   "%s#%s" % (bet_info.get("date") or now_dt.strftime("%Y-%m-%d"),
                              bet_info.get("slot") or now_dt.strftime("%H:%M")))
    data = getattr(state, "data", None)
    if data is None:
        return None
    race = dict(data.get("liujie_race") or {})
    if race.get("last_settled") == round_id:
        return {"claimed": False, "promoted": False, "round_id": round_id,
                "champion": race.get("champion")}

    champion = snapshot.get("champion") if snapshot.get("champion") in pool else strategy
    role = snapshot.get("role")
    promoted = False
    if role == "challenger" and strategy != champion:
        stats = liujie_race_stats(cfg)
        promoted = liujie_race_can_promote(stats, strategy, champion)
        old_champion = champion
        if promoted:
            champion = strategy
        defenses = 0
        challenger = _liujie_race_next(pool, champion, after=strategy)
    else:
        old_champion = champion
        defenses = min(LIUJIE_RACE_DEFENSES, int(snapshot.get("defenses") or 0) + 1)
        challenger = snapshot.get("next_challenger")
        if challenger not in pool or challenger == champion:
            challenger = _liujie_race_next(pool, champion)

    race.update({
        "champion": champion,
        "next_challenger": challenger,
        "defenses": defenses,
        "last_settled": round_id,
        "last_result": {"round_id": round_id, "strategy": strategy,
                        "outcome": outcome, "promoted": promoted},
        "updated_at": now_dt.isoformat(timespec="seconds"),
    })
    data["liujie_race"] = race
    state.save()
    out = {"claimed": True, "promoted": promoted, "round_id": round_id,
           "old_champion": old_champion, "champion": champion,
           "next_challenger": challenger, "defenses": defenses}
    record_liujie(cfg, event="race_settle",
                  slot=bet_info.get("slot"), role=role, strategy=strategy,
                  outcome=outcome, **out)
    return out


def liujie_auto_pick(cfg, state=None):
    """auto：按近期胜率从策略池择优；样本不足（默认每策略 2 场）回退 auto_fallback。
    并列时取样本多者，再并列按策略池顺序。"""
    lj = cfg.liujie or {}
    pool = [s for s in (lj.get("auto_pool") or LIUJIE_PICK_STRATEGIES)
            if s in LIUJIE_PICK_STRATEGIES]
    min_samples = int(lj.get("auto_min_samples") or 2)
    stats = liujie_strategy_stats(cfg, state)
    eligible = [(s, stats[s]) for s in pool if stats[s]["n"] >= min_samples]
    if not eligible:
        return str(lj.get("auto_fallback") or "follow")
    best = max(eligible, key=lambda x: (x[1]["rate"], x[1]["n"], -pool.index(x[0])))
    return best[0]


def liujie_strategy(cfg, state=None, resolve_auto=True):
    """本场实际执行的策略。auto 会解析成具体策略名（follow/avoid/off/predict），
    让 predict_next_support 等调用方无需改动；resolve_auto=False 时原样返回 auto
    （供控制台显示配置值）。

    优先级：控制台覆盖（state.liujie_strategy）→ config liujie.strategy →
    旧键 skip_last_winner（true→avoid，false→off）。读不出/写错按 avoid 兜底。
    """
    data = (getattr(state, "data", None) if state is not None else None) or {}
    val = str(data.get("liujie_strategy") or "").strip().lower()
    if val not in LIUJIE_STRATEGIES:
        val = str((cfg.liujie or {}).get("strategy") or "").strip().lower()
    if val == "auto":
        return liujie_auto_pick(cfg, state) if resolve_auto else "auto"
    if val in LIUJIE_STRATEGIES:
        return val
    return "avoid" if (cfg.liujie or {}).get("skip_last_winner", True) is not False else "off"


def liujie_loss_streak(cfg):
    """尾部连续输的场数 + 最近一场输时用的策略。

    从本机台账算，不需要额外 state 键；赢一场立即清零。
    返回 (streak, last_lose_strategy)。
    """
    streak = 0
    last_strategy = None
    for _, _, strategy, outcome in reversed(liujie_outcomes(cfg)):
        if outcome != "lose":
            break
        streak += 1
        if last_strategy is None:      # reversed 先遇到的是最近一场输
            last_strategy = strategy
    return streak, last_strategy


def liujie_loss_switch(cfg, strategy=None):
    """连输动态切换策略（用户 2026-11-26，2026-11-27 按回测收紧）。

    仅对动态策略 adaptive/auto 生效；fixed 策略（follow/avoid/off/predict）是用户
    显式选择，不擅自覆盖（VM 故意固定 avoid 和 Mac 错开押注）。

    2026-11-27 按 11-26 台账改：原「连输 2 场就按池顺序切一格」在昨天切了三次
    （predict→off→avoid），越切越差——切到 avoid 那次正是全天最差策略（回测 9%）。
    现在：① 阈值默认抬到 4 场，别刚输两场就乱动；② 池里默认不含 avoid；
    ③ 切换目标取池内近期胜率最高者（有样本时），不再机械轮转。
    赢一场自动回到原策略。

    返回 {"active", "streak", "effective", "reason"}。
    """
    lj = cfg.liujie or {}
    threshold = int(lj.get("loss_switch_after") or 0)
    if strategy not in ("adaptive", "auto") or threshold <= 0:
        return {"active": False, "streak": 0, "effective": strategy, "reason": ""}
    streak, last_strategy = liujie_loss_streak(cfg)
    if streak < threshold:
        return {"active": False, "streak": streak, "effective": strategy, "reason": ""}
    pool = [s for s in (lj.get("loss_switch_pool") or
                        ("predict", "follow", "off"))
            if s in LIUJIE_PICK_STRATEGIES]
    if not pool:
        return {"active": False, "streak": streak, "effective": strategy, "reason": ""}
    # 优先切到池内近期「有正胜率」的最高者；样本不足或全是 0 胜再按池顺序轮转
    # （避免把「最近两场都输的那个策略」再选回来）
    stats = liujie_strategy_stats(cfg)
    min_n = int(lj.get("auto_min_samples") or 2)
    eligible = [(s, stats[s]) for s in pool
                if s != last_strategy and stats[s]["n"] >= min_n
                and stats[s]["rate"] > 0]
    if eligible:
        effective = max(eligible, key=lambda x: (x[1]["rate"], x[1]["n"],
                                                 -pool.index(x[0])))[0]
        why = "连输%d场→切%s(近%d场胜率%.0f%%)" % (
            streak, effective, stats[effective]["n"],
            stats[effective]["rate"] * 100)
    else:
        idx = (pool.index(last_strategy) + 1) % len(pool) if last_strategy in pool else 0
        effective = pool[idx]
        why = "连输%d场→切换%s" % (streak, effective)
    return {"active": True, "streak": streak, "effective": effective, "reason": why}


def liujie_regime(cfg, state=None, rounds=None, limit=None, streak_need=None):
    """判断当前处于「连庄期」还是「轮转期」（用户 2026-11-25 选的轮转自适应依据）。

    取最近 limit 场冠军（新的在前）：若开头有连续 streak_need 场相同冠军 → 连庄期，
    此时跟榜首（follow）合理；否则视为轮转期 → 走 predict 打分（日内主导）。

    2026-11-27 回测改：轮转期原先「避开上场榜首」是错的——11-20~11-26 共 22 场，
    硬排除榜首命中 2 场（9%），跟随 6 场（27%），日内主导 9 场（41%）。因为榜单
    冠军有明显惯性（冠军常延续 2~3 场，11-23 佛 3/3、11-26 道 4/6），排除榜首
    等于系统性地押「非冠军」。轮转期现在交给 predict 打分（日内夺冠次数权重最高）。
    样本不足（<streak_need 场）按连庄期处理，保持旧的跟随行为不突然改变。

    返回 {"regime": "streak"/"rotation"/"unknown", "streak": n,
          "winners": [...], "effective": "follow"/"predict"}。
    """
    lj = cfg.liujie or {}
    limit = int(limit or lj.get("adaptive_window") or 6)
    # 2026-12-19：台账里上一场榜首连庄仅 4/55（近一周 2/23），连庄 2 场后跟随实测也输，
    # 默认阈值从 2 提到 3（连续 3 场同冠军才跟随），避免频繁触发 follow。
    streak_need = int(streak_need or lj.get("adaptive_streak") or 3)
    if rounds is None:
        rounds = read_liujie_rounds(cfg, limit=limit)
    winners = []
    for row in rounds:
        f = (row.get("first") or {}).get("faction")
        if f in FACTION_FULL:
            winners.append(f)
        if len(winners) >= limit:
            break
    if len(winners) < streak_need:
        return {"regime": "unknown", "streak": 0, "winners": winners, "effective": "follow"}
    streak = 1
    for w in winners[1:]:
        if w == winners[0]:
            streak += 1
        else:
            break
    regime = "streak" if streak >= streak_need else "rotation"
    # 轮转期不再走 avoid（2026-11-27 按回测改）：11-20~11-26 共 22 场，硬排除上场
    # 榜首只中 2 场（9%），盲目跟随 6 场（27%），日内主导 9 场（41%）。轮转期改走
    # predict 打分，由「今日已夺冠次数」主导选阵营，允许继续押上场榜首。
    return {"regime": regime, "streak": streak, "winners": winners,
            "effective": "follow" if regime == "streak" else "predict"}


# ---- 跨机对家阵营：VM 押过的组，Mac 不碰（用户 2026-11-23）----
# 同一游戏两台在跑（Mac + VMware 里的 Windows）。押同一阵营等于浪费一份本金，
# 所以分工：Windows 端（VM）押完把当日阵营写进 VMware 共享目录的
# windows/.wxmacro/liujie_peer.json，Mac 端每场应援前读它，把对家已经押过的
# 阵营从预测里剔掉，改押剩下的最高分。写入/读取由各自 config.yaml 决定：
#   VM（windows/config.yaml）publish_peer: true
#   Mac（config.yaml）       avoid_peer: true
# 文件只记当天（date 字段），跨天自动失效；VM 写不进共享目录就只记本地台账，
# Mac 读不到就退回原规则——任何一端出问题都不会把应援卡死。
PEER_BET_FILE = "liujie_peer.json"
# VMware 共享目录里本项目的相对位置候选（2026-11-24 两台 VM + 项目改名后）。
# 两台 VM 可能从不同的共享位置启动，Mac 也可能把项目放在 Qoder 或 黑神话 下；
# 依次探测，谁存在用谁。bat 里同步/诊断同样按这个候选列表找源。
PEER_SHARE_RELS = (
    os.path.join("Qoder", "2026-11-18", "e1ddaa13", "wechat-macro", "windows"),
    os.path.join("黑神话", "wechat-macro", "windows"),
)
# 兼容旧代码里可能引用的单值
PEER_SHARE_REL = PEER_SHARE_RELS[0]


def peer_enabled(cfg):
    """Mac 端是否开启「避开对家」：liujie.avoid_peer。"""
    return (cfg.liujie or {}).get("avoid_peer", False) is True


def peer_publish_enabled(cfg):
    """VM 端是否把当日押注写进共享目录：liujie.publish_peer。"""
    return (cfg.liujie or {}).get("publish_peer", False) is True


def peer_side(cfg):
    """本机在对家台账里的身份（默认 vm，第二台 VM 配 vm2）。

    两台 VM 同时多开时，各自写 liujie_peer_<side>.json，互不覆盖；
    Mac 端读所有文件合并。默认 vm 仍写 liujie_peer.json（向后兼容旧部署）。

    优先级：环境变量 WXMACRO_PEER_SIDE > config liujie.peer_side > "vm"。
    两台 VM 共用一份 config.yaml（从共享目录同步），所以第二台用环境变量区分，
    不必改共享配置（改了会被第一台同步过去）。
    """
    env = str(os.environ.get("WXMACRO_PEER_SIDE") or "").strip()
    return env or str((cfg.liujie or {}).get("peer_side") or "vm").strip() or "vm"


def peer_file_name(cfg):
    """本机要写的台账文件名：vm → liujie_peer.json，vm2 → liujie_peer_vm2.json。"""
    side = peer_side(cfg)
    return PEER_BET_FILE if side == "vm" else "liujie_peer_%s.json" % side


def peer_bet_paths(cfg):
    """读取方（Mac）要扫描的所有对家台账路径（主台账在前，其余 side 在后）。

    liujie.peer_file 可显式覆盖成单个路径（绝对路径或按项目根的相对路径），
    此时只扫这一个文件，便于测试/特殊部署。
    """
    rel = str((cfg.liujie or {}).get("peer_file") or "").strip()
    root = os.path.dirname(os.path.abspath(cfg.state_dir))
    if rel:
        p = rel if os.path.isabs(rel) else os.path.join(root, rel)
        return [p]
    d = os.path.join(root, "windows", ".wxmacro")
    # 默认台账（第一台 vm）在前，保持历史顺序稳定；其余 side 追加在后。
    paths = [os.path.join(d, PEER_BET_FILE)]
    for s in ((cfg.liujie or {}).get("peer_sides") or []):
        s = str(s).strip()
        if s and s != "vm":
            paths.append(os.path.join(d, "liujie_peer_%s.json" % s))
    return paths


def peer_bet_path(cfg):
    """兼容旧接口：返回默认（第一台 vm）台账路径（Mac 读取现在走 peer_bet_paths 合并）。"""
    return peer_bet_paths(cfg)[0]


def peer_write_dir(cfg):
    """写入方（VM）的目标目录：VMware 共享目录里 windows/.wxmacro。

    依次尝试 WXMACRO_PEER_DIR（bat 里显式给）、WXMACRO_SHARE_SRC\\.wxmacro
    （同步脚本发现的共享源）、\\\\vmware-host\\Shared Folders\\*\\<各候选路径>\\.wxmacro。
    都找不到返回 None：宁可不写，也不往本地镜像里写一份 Mac 永远读不到的文件。
    """
    env = os.environ.get("WXMACRO_PEER_DIR")
    if env:
        return env
    src = os.environ.get("WXMACRO_SHARE_SRC")
    if src:
        return os.path.join(src, ".wxmacro")
    if os.name != "nt":
        return None
    try:
        import glob as _glob
        for base in _glob.glob(os.path.join("\\\\vmware-host\\Shared Folders", "*")):
            for rel in PEER_SHARE_RELS:
                shared = os.path.join(base, rel)
                if os.path.isdir(shared):
                    return os.path.join(shared, ".wxmacro")
    except Exception:
        return None
    return None


def read_peer_bets(cfg, now=None):
    """读所有对家（多台 VM）当日押注台账并合并。

    2026-11-24：用户两台 VM 同时多开，每台写自己的 liujie_peer_<side>.json。
    这里扫描所有台账（配置 peer_sides + 磁盘上实际存在的 liujie_peer_*.json），
    合并当天的 bets，factions 按押注先后去重。

    返回 {path, exists, date, side, bets, factions, stale, peers}：
    - factions 是所有对家押过的阵营（单字、去重）；
    - peers 是每台对家的详情 [{side, date, bets, factions, stale, path}]；
    - 全部不存在 → exists=False；全部过期 → stale=True；部分过期只算今天的；
    - path 保留主台账路径（控制台展示用），新接口看 peers。
    """
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")

    paths = list(peer_bet_paths(cfg))
    # 默认台账（第一台 vm）在前；自动发现磁盘上额外的 liujie_peer_<side>.json
    # （第二台 VM 可能没在 Mac 配置里登记）
    default_path = paths[0]
    try:
        import glob as _glob
        d = os.path.dirname(default_path)
        for p in _glob.glob(os.path.join(_glob.escape(d), "liujie_peer_*.json")):
            if p not in paths:
                paths.append(p)
    except Exception:
        pass

    out = {"path": default_path, "exists": False, "date": None, "side": None,
           "bets": [], "factions": [], "stale": False, "peers": []}
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        out["exists"] = True
        side = str(data.get("side") or "vm")
        fresh = data.get("date") == today
        row_bets = [b for b in (data.get("bets") or []) if isinstance(b, dict)
                    and b.get("faction") in FACTION_FULL] if fresh else []
        row_factions = []
        for b in row_bets:
            if b["faction"] not in row_factions:
                row_factions.append(b["faction"])
        out["peers"].append({
            "side": side, "date": data.get("date"), "path": path,
            "bets": row_bets, "factions": row_factions, "stale": not fresh,
        })
        if fresh:
            out["date"] = today
            out["bets"].extend(row_bets)
            for f in row_factions:
                if f not in out["factions"]:
                    out["factions"].append(f)
        else:
            out["stale"] = True
    # 本机台账里的当日押注（排除本机实例）并进来：共享目录没挂上时，
    # 这一步仍能看到别的号押了什么；文件里已经有同 slot 同阵营的不重复计。
    for bet in ledgerdb.liujie_bets(cfg, today, exclude_instance=ledgerdb.instance_name(cfg)):
        side = str(bet.get("side") or "db")
        faction = bet.get("faction")
        if faction not in FACTION_FULL:
            continue
        peer = next((p for p in out["peers"] if p["side"] == side), None)
        if peer is None:
            peer = {"side": side, "date": today, "path": "db",
                    "bets": [], "factions": [], "stale": False}
            out["peers"].append(peer)
        if any(b.get("slot") == bet.get("slot") and b.get("faction") == faction
               for b in peer["bets"]):
            continue
        row = {"faction": faction, "name": FACTION_FULL[faction],
               "amount": bet.get("amount"), "slot": bet.get("slot"),
               "at": bet.get("at"), "source": "db"}
        peer["bets"].append(row)
        out["bets"].append(row)
        if faction not in peer["factions"]:
            peer["factions"].append(faction)
        if faction not in out["factions"]:
            out["factions"].append(faction)
        out["exists"] = True
        out["date"] = today
        out["stale"] = False
    # 有一台是今天的就不算整体过期（旧单 VM 用例依赖 stale 只在全过期时为 True）
    if out["peers"] and any(not p["stale"] for p in out["peers"]):
        out["stale"] = False
    return out


def peer_excluded(cfg, now=None):
    """Mac 端要避开的对家阵营（单字列表）；开关没开或对家今天没押 → []。"""
    if not peer_enabled(cfg):
        return []
    return read_peer_bets(cfg, now)["factions"]


def publish_peer_bet(cfg, faction, amount, now=None, slot=None):
    """押注成功后广播当日阵营。

    2026-12-13 起不再用共享数据库：押注先写本机台账（.wxmacro/liujie_bets.json），
    共享目录的 json 仍照写（旧部署/共享目录可用时双保险）。都失败只记台账，
    绝不影响发送主流程。返回 "local"（写进本机台账）或共享目录路径；都没写成功返回 None。
    """
    if faction not in FACTION_FULL:
        return None
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    slot = slot or now.strftime("%H:%M")
    # 本机台账不看 publish_peer 开关：先记本机，后续控制台/策略都读这份
    local_ok = ledgerdb.liujie_record_bet(cfg, today, slot, faction, amount)
    if not peer_publish_enabled(cfg):
        return "local" if local_ok else None
    d = peer_write_dir(cfg)
    if not d:
        record(cfg, "peer_publish_skip", reason="找不到共享目录（WXMACRO_PEER_DIR / WXMACRO_SHARE_SRC / VMware 共享）")
        return "local" if local_ok else None
    # 每台 VM 写自己的文件，别和另一台读-改-写同一个（2026-11-24 两台同时多开）
    side = peer_side(cfg)
    path = os.path.join(d, peer_file_name(cfg))
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            old = json.load(fh)
        if isinstance(old, dict) and old.get("date") == today:
            data = old
    except (OSError, ValueError):
        data = {}
    if data.get("date") != today:
        data = {"date": today, "side": side, "bets": []}
    bets = [b for b in (data.get("bets") or [])
            if isinstance(b, dict) and b.get("faction") in FACTION_FULL
            and b.get("slot") != slot]
    bets.append({"faction": faction, "name": FACTION_FULL[faction],
                 "amount": int(amount), "at": time.time(), "slot": slot})
    data["bets"] = bets
    data["updated"] = now.strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as exc:
        record(cfg, "peer_publish_skip", reason="写共享目录失败：%s" % exc)
        return None
    record(cfg, "peer_publish", side=side, faction=faction, name=FACTION_FULL[faction],
           amount=int(amount), slot=slot, path=path)
    return path

# ---- 下一场应援：确定性预测 + 金额档位（用户 2026-11-22）----
# 规则：① 上一场第 1 名一般不会再是下一场第 1 名 → 硬排除；
#       ② 其余按「历史夺冠热度 + 久未夺冠轮转 + 上场榜单第 2/3 名」打分；
#       ③ 不掷随机数：控制台每 2 秒刷新，随机预测会一直跳，也没法复盘。
PREDICT_WINDOW = 20


# 押注三档（用户 2026-11-23）：100 万 / 500 万 / 1000 万。
# 赢一场升一档、输一场降一档，1000 万封顶、100 万保底（一直输就 100 万）。
STAKE_TIERS = 3


def liujie_stake_tier(state=None):
    """当前押注档位 0/1/2 → 100 万 / 500 万 / 1000 万，持久化在 state.json。

    兼容旧存档：还没有 liujie_stake_tier 时，按旧布尔 liujie_stake_low /
    liujie_last_result 判定（判输过 → 最低档）；全新状态 → 满档 1000 万。
    """
    data = (getattr(state, "data", None) if state is not None else None) or {}
    raw = data.get("liujie_stake_tier")
    if raw is None:
        if data.get("liujie_stake_low") or data.get("liujie_last_result") == "lose":
            return 0
        return STAKE_TIERS - 1
    try:
        return max(0, min(STAKE_TIERS - 1, int(raw)))
    except (TypeError, ValueError):
        return STAKE_TIERS - 1


def _next_tier_from(tier, scored):
    """档位推进的纯函数：赢升一档（封顶）、输直接回 100 万保底。

    单独抽出来给台账结算用（ledgerdb.liujie_settle 的 next_tier 回调），
    保证「直接改 state」和「走台账结算」用的是同一条阶梯规则。
    """
    try:
        cur = 0 if tier is None else max(0, min(STAKE_TIERS - 1, int(tier)))
    except (TypeError, ValueError):
        cur = STAKE_TIERS - 1
    if scored == "win":
        return min(STAKE_TIERS - 1, cur + 1)
    if scored == "lose":
        return 0
    return cur


def liujie_next_stake_tier(state, scored):
    """2026-11-25 用户新规：输一场直接回 100 万保底，赢一场升一档。

    100 万 →（赢）500 万 →（再赢）1000 万封顶；中间任何一场输都立刻打回
    100 万，不再「逐档降」（之前 1000 万输一场只降 500 万，违背用户要的
    「连输就 100 万」）。判输赢的时点也从每天 21:50 一张榜改到每场榜单。
    """
    return _next_tier_from(liujie_stake_tier(state), scored)


def _set_stake_tier(state, tier, at=None, save=False):
    """写本地档位 + 打时间戳（台账按这个时间戳做 LWW 合并）。"""
    if state is None:
        return tier
    data = getattr(state, "data", None)
    if data is None:
        return tier
    tier = max(0, min(STAKE_TIERS - 1, int(tier)))
    data["liujie_stake_tier"] = tier
    data["liujie_stake_tier_at"] = (at or datetime.now().isoformat(timespec="seconds"))
    data["liujie_stake_low"] = tier < STAKE_TIERS - 1
    if save:
        state.save()
    return tier


def sync_liujie_tier(cfg, state=None, now=None):
    """把台账里的争霸档位与本地 state 对齐（新者胜），返回当前档位。

    2026-12-13 起没有共享数据库，ledgerdb.available() 恒为 False，
    这里直接返回本地 state 的档位，不做任何远端同步。
    """
    if state is None:
        return None
    local = liujie_stake_tier(state)
    if not ledgerdb.available(cfg):
        return local
    got = ledgerdb.liujie_tier(cfg)
    local_at = str((getattr(state, "data", {}) or {}).get("liujie_stake_tier_at") or "")
    if not got:
        # 库里还没有：把本机现值作为初始值推上去（带上时间戳，后续按 LWW 比）
        ledgerdb.liujie_set_tier(cfg, local,
                                 at=local_at or datetime.now().isoformat(timespec="seconds"))
        return local
    db_at = str(got.get("at") or "")
    if db_at > local_at:
        tier = _set_stake_tier(state, got["tier"], at=db_at)
        if tier != local:
            record(cfg, "liujie_tier_sync", was=local, now=tier,
                   by=got.get("by"), at=db_at, why="台账档位更新")
        return tier
    if local_at and local_at > db_at:
        ledgerdb.liujie_set_tier(cfg, local, at=local_at)
    return local


def liujie_bet_amount(cfg, state=None):
    """下一场首押金额（用户 2026-11-23 三档阶梯）：

    100 万 → 500 万 → 1000 万；赢一场升一档、输一场降一档，
    1000 万封顶、100 万保底（连输一直 100 万）。档位写进 state.json，
    重启不会冲掉。金额取 cfg.liujie 的 bet_after_loss / bet_win_min /
    bet_default（旧键 bet_min/bet_max 兼容回退）。

    追加应援走 cfg.liujie.append_amount（100 万），不受本档位影响。
    """
    lj = cfg.liujie or {}
    tiers = (
        int(lj.get("bet_after_loss") or lj.get("bet_min") or 1000000),   # 0: 100 万
        int(lj.get("bet_win_min") or 5000000),                            # 1: 500 万
        int(lj.get("bet_default") or lj.get("bet_max") or 10000000),      # 2: 1000 万
    )
    return tiers[liujie_stake_tier(state)]


def liujie_effective_amount(cfg, state=None, strategy=None, regime=None):
    """首押金额：严格按胜负档位 100 万 → 500 万 → 1000 万（2026-11-25 用户）。

    输一场归零到 100 万、赢一场升一档、1000 万封顶。strategy/regime 只决定
    「押哪个阵营」，不再干涉金额——之前 adaptive 轮转期额外降一档会让赢了也
    停在 100 万，和用户的金额规则冲突。predict_next_support 与 execute_task
    共用这一处口径。
    """
    if strategy == "race":
        return LIUJIE_RACE_AMOUNT
    return liujie_bet_amount(cfg, state)


def apply_reply_halt(cfg, state, task, blob, now=None):
    """回复里出现 halt_on 字样 → 该任务今天停机（用户 2026-11-23）。

    邪族这类世界 boss 一般 15 分钟就被全服打掉，配置的 20:00-20:16 只是上界：
    回复已经说「已结束 / 已消灭」还继续发「邪族#a」，既打不到还刷屏。
    命中后写 state.data["task_halt"][name] = 今天，State.due 当天静默跳过，
    隔天日期不匹配自动失效，下次活动又能正常发。返回命中的关键词（没命中 None）。
    """
    keys = [str(k) for k in (task.get("halt_on") or []) if str(k).strip()]
    if not keys or not blob:
        return None
    text = ocr.normalize(blob)
    # 2026-12-01：只匹配最后一条 @ 回复。messages 区域是整屏历史，里面别的活动/
    # 上一个任务的「已结束/不存在」很常见；按整屏匹配会把邪族这种当天任务误杀
    # （20:00 一条技能都没发，就是被 19:xx 的旧回复判了停机）。
    # 2026-12-17 飞升台：群里插话常把游戏回执挤到倒数第 2、3 段，只看最后一段就
    # 认不到、继续每 9 分钟白发到窗口末尾。halt_tail 控制往回看几段，默认 1 保持旧行为。
    tail = max(1, int(task.get("halt_tail") or 1))
    parts = text.split("@")
    last = "@".join(parts[-tail:]) if len(parts) > tail else text
    hit = next((k for k in keys if k in last), None)
    if not hit:
        return None
    day = (now or datetime.now()).strftime("%Y-%m-%d")
    state.data.setdefault("task_halt", {})[task["name"]] = day
    state.save()
    record(cfg, "task_halt", task=task["name"], keyword=hit,
           why="回复已显示活动结束，今日不再发")
    return hit


def predict_next_support(cfg, state=None, rounds=None, limit=PREDICT_WINDOW, peer=None,
                         now=None):
    """确定性预测下一场应援阵营 + 金额，返回可直接展示的 dict。

    不使用随机数；输入是 read_liujie_rounds 的「新的在前」榜单行。
    peer：对家（VM）今天押过的单字阵营列表；None 时按 liujie.avoid_peer 自己读
    共享目录台账。剔除对家后仍有候选才真剔（全剔光就退回原榜单，宁可撞也不空）。
    now：判定「今日已结算场次」用（日内主导权重），默认取本机当前时间。
    返回 faction/name/amount/command/exclude/reason/scores/stats/stake_low/peer。
    """
    lj = cfg.liujie or {}
    # 下注前先对齐档位（2026-12-13 起台账是本机的，sync 直接返回本地值）。
    if state is not None:
        sync_liujie_tier(cfg, state)
    rows = rounds if rounds is not None else read_liujie_rounds(cfg, limit=limit)
    winners = []
    for row in rows:
        f = (row.get("first") or {}).get("faction")
        if f in FACTION_FULL:
            winners.append(f)
    data = (getattr(state, "data", None) if state is not None else None) or {}
    # 上一场榜首（不论策略都要算，follow 要用它、avoid 要排除它）
    last_winner = liujie_last_winner(state, cfg) if state is not None else (winners[0] if winners else None)
    if last_winner not in FACTION_FULL:
        last_winner = winners[0] if winners else None
    configured_strategy = liujie_strategy(cfg, state, resolve_auto=False)
    strategy = liujie_strategy(cfg, state)
    regime = None
    race = None
    effective = strategy
    if strategy == "race":
        race = liujie_race_selection(cfg, state)
        effective = race["strategy"]
    elif strategy == "adaptive":
        regime = liujie_regime(cfg, state=state, rounds=rows, limit=6)
        effective = regime["effective"]
    # 连输动态切换优先于冠军连庄/轮转判定；auto 用配置值判资格（解析后的具体
    # 策略是 follow/avoid 等，会被当成固定策略而错过切换），赢一场自动恢复。
    loss_switch = liujie_loss_switch(cfg, strategy=configured_strategy)
    if loss_switch["active"]:
        effective = loss_switch["effective"]
    exclude = last_winner if effective == "avoid" else None
    peer_info = None
    if peer is None:
        if peer_enabled(cfg):
            peer_info = read_peer_bets(cfg)
            peer = peer_info["factions"]
        else:
            peer = []
    peer_all = [f for f in (peer or []) if f in FACTION_FULL]
    peer_set = [f for f in peer_all if f != exclude]

    scores = {f: 0.0 for f in FACTION_FULL}
    # 2026-12-19 按台账优化（11-29~12-19 共 55 场；近一周 12-13~12-19 23 场）：
    #  上场排名 → 下一场夺冠率：1名 7% / 2名 22% / 3名 13% / 4名 24% / 5名 20% / 6名 13%；
    #  当日已夺冠阵营更不容易连庄（冠军 daycnt 0.19 vs 其他 0.28）；
    #  越久未夺冠越容易轮到（冠军 since 4.78 vs 其他 3.55）。
    #  旧版「近期夺冠热度 / 今日夺冠次数」是正向加分，方向与数据相反，改为扣分；
    #  回测命中率由旧版 ~11% 提升到近一周 9/23=39%、全量 16/55=29%。
    drought_weight = float(lj.get("drought_weight", 0.25) or 0)
    drought_cap = int(lj.get("drought_cap", 8) or 8)
    heat_weight = float(lj.get("recent_heat_weight", 0.0) or 0)
    for i, f in enumerate(winners):
        if heat_weight:
            scores[f] += max(0.2, 1.0 - i * 0.05) * heat_weight
    for f in FACTION_FULL:
        since = next((i for i, w in enumerate(winners) if w == f), len(winners))
        scores[f] += min(since, max(0, drought_cap)) * drought_weight  # 久未夺冠轮转
    last_ranked = (data.get("liujie_last") or {}).get("ranked") or []
    if not last_ranked and rows:
        last_ranked = rows[0].get("ranked") or []
    rank_bonus = lj.get("rank_bonus")
    if not isinstance(rank_bonus, dict):
        rank_bonus = {2: 1.0, 4: 1.0}
    rank_bonus = {int(str(k).strip()): float(v)
                  for k, v in rank_bonus.items() if str(k).strip().isdigit()}
    for idx, r in enumerate(last_ranked, start=1):
        f = r.get("faction")
        if f in scores:
            scores[f] += rank_bonus.get(idx, 0.0)       # 上期第 2/4 名命中率最高
    # 日内反热度：当天已夺冠次数越多越扣分（旧 day_weight 正向加分已按回测废弃）
    day_penalty = float(lj.get("day_penalty", 2.0) or 0)
    day_counts = {}
    if day_penalty:
        today = (now or datetime.now()).strftime("%Y-%m-%d")
        for row in rows:
            ts = str(row.get("ts") or "")
            f = (row.get("first") or {}).get("faction")
            if ts[:10] == today and f in FACTION_FULL:
                day_counts[f] = day_counts.get(f, 0) + 1
        for f, k in day_counts.items():
            scores[f] -= k * day_penalty
    fallback = str(lj.get("faction") or "妖族")[:1]
    if fallback in scores:
        scores[fallback] += 0.1                         # 无历史时按配置兜底
    if last_winner in scores:
        if effective == "avoid":
            scores[last_winner] = -1e6                  # 显式选 avoid：仍硬排除榜首
        elif effective == "predict":
            # 上场榜首下一场连庄率仅 7%（近一周 9%），改为强扣分（默认 -2.0）。
            scores[last_winner] -= float(lj.get("avoid_penalty", 2.0) or 0)
    if effective == "follow" and last_winner in scores:
        scores[last_winner] += 5.0                      # 跟随榜首：稳定压过其它打分项

    ranked_scores = sorted(((f, s) for f, s in scores.items() if s > -1e6),
                           key=lambda x: (-x[1], list(FACTION_FULL).index(x[0])))
    # 对家剔除：只在剔完还有候选时生效，否则保持原榜单（避免无阵营可押）
    picked_from = ranked_scores
    if peer_set:
        trimmed = [x for x in ranked_scores if x[0] not in peer_set]
        if trimmed:
            picked_from = trimmed
        else:
            peer_set = []
    if effective == "follow" and last_winner and last_winner not in peer_set:
        pick = last_winner                              # A：跟随上一场第 1 名
    else:
        pick = picked_from[0][0] if picked_from else next(f for f in FACTION_FULL if f != exclude)
    amount = liujie_effective_amount(cfg, state, strategy=strategy, regime=regime)
    wins = sum(1 for r in rows if r.get("scored") == "win")
    losses = sum(1 for r in rows if r.get("scored") == "lose")
    bits = []
    if race:
        if race["role"] == "challenger":
            bits.append("赛马第4场挑战：%s挑战%s" % (race["strategy"], race["champion"]))
        else:
            bits.append("赛马守擂第%d/3场：%s；下一挑战者%s" % (
                race["cycle_position"], race["champion"], race["next_challenger"] or "无"))
    elif loss_switch["active"]:
        bits.append(loss_switch["reason"])
    elif strategy == "adaptive":
        if regime["regime"] == "rotation":
            bits.append("轮转期(近%d场无连庄)按久未夺冠轮转+反热度打分" % len(regime["winners"]))
        elif regime["regime"] == "streak":
            bits.append("连庄期(近%d场同族)跟随榜首" % regime["streak"])
        else:
            bits.append("样本不足，暂按跟随榜首")
    if effective == "follow" and last_winner:
        if pick == last_winner:
            bits.append("跟随上场榜首%s" % FACTION_FULL[last_winner])
        else:
            bits.append("上场榜首%s被对家压走，改押次优" % FACTION_FULL[last_winner])
    elif exclude:
        bits.append("排除上场榜首%s" % FACTION_FULL[exclude])
    elif strategy == "predict":
        bits.insert(0, "确定性预测打分")
    if peer_set:
        bits.append("避开对家%s" % "、".join(FACTION_FULL[f] for f in peer_set))
    if len(peer_all) > 1 and not peer_set:
        bits.append("对家已押满，无法再避")
    if winners:
        bits.append("近%d场夺冠热度" % len(winners))
    if day_counts:
        best_day = max(day_counts.items(), key=lambda x: (x[1], -list(FACTION_FULL).index(x[0])))
        bits.append("今日%s已夺冠%d场" % (FACTION_FULL[best_day[0]], best_day[1]))
    if last_ranked and effective != "follow":
        bits.append("参考上期2/4名")
    if not winners:
        bits.append("暂无历史榜单，按配置兜底")
    return {
        "regime": regime["regime"] if regime else None,
        "effective_strategy": effective,
        "race": race,
        "race_stats": liujie_race_stats(cfg) if race else None,
        "faction": pick,
        "name": FACTION_FULL[pick],
        "amount": amount,
        "command": "应援%s#%d" % (FACTION_FULL[pick], amount),
        "strategy": strategy,
        "follow_winner": FACTION_FULL.get(last_winner, "—") if last_winner else "—",
        "exclude": exclude,
        "exclude_name": FACTION_FULL.get(exclude, "—") if exclude else "—",
        "peer_excluded": [FACTION_FULL[f] for f in peer_set],
        "peer": peer_info,
        "reason": "、".join(bits) or "按配置兜底",
        "scores": [{"name": FACTION_FULL[f], "score": round(s, 2)} for f, s in ranked_scores[:6]],
        "stats": {"wins": wins, "losses": losses,
                  "win_rate": round(wins * 100.0 / (wins + losses), 1) if wins + losses else None,
                  "rounds": len(rows), "sample": len(winners)},
        "stake_low": liujie_stake_tier(state) < STAKE_TIERS - 1,   # 非满档即降档
        "stake_tier": liujie_stake_tier(state),
        "stake_amount": amount,
        "loss_streak": loss_switch["streak"],
        "loss_switch": loss_switch["effective"] if loss_switch["active"] else None,
    }


def support_faction_of(text):
    """「应援妖族#1000000」→ 单字阵营；读不出返回 None。"""
    m = re.match(r"应援([神佛道巫妖龙])(?:族|教|界|阵营)?#(\d+)", text or "")
    return m.group(1) if m else None


def liujie_support_command(cfg, state):
    """下一场应援指令（用户 2026-11-23 定稿 A）：
    - 阵营：strategy=follow 时直接押上一场榜首（用户 2026-11-23 选定）；
      avoid（旧默认）仍硬排除榜首；off 完全不看榜首。
      默认走 predict_next_support()；use_prediction=false 回退旧「上期第 2/3 名随机」。
    - 金额：三档 100/500/1000 万，赢升一档、输降一档，封顶保底；追加另算。
    返回 (指令, 阵营, 金额)。
    """
    lj = cfg.liujie or {}
    # 下注前对齐共享档位（VM 判榜升档、主机下一场就能用上）
    sync_liujie_tier(cfg, state)
    # 配置里若还写着旧名「巫族」，实际指令必须用「巫教」，否则游戏不认
    fallback_faction = normalize_faction_name(str(lj.get("faction") or "妖族"))
    # 这里只看 state：生产环境启动时 backfill_liujie_winner 会把台账榜首补进 state；
    # 预测路径内部自己带 cfg 回退台账，两条路径都不会漏掉榜首。
    configured_strategy = liujie_strategy(cfg, state, resolve_auto=False)
    strategy = liujie_strategy(cfg, state)
    effective = strategy
    if strategy == "adaptive":
        effective = liujie_regime(cfg, state=state)["effective"]
    loss_switch = liujie_loss_switch(cfg, strategy=configured_strategy)
    if loss_switch["active"]:
        effective = loss_switch["effective"]
    winner = liujie_last_winner(state) if effective == "avoid" else None
    amount = liujie_bet_amount(cfg, state)
    peer_set = peer_excluded(cfg)

    if strategy == "race" or lj.get("use_prediction", True) is not False:
        pred = predict_next_support(cfg, state, peer=peer_set)
        return pred["command"], pred["name"], pred["amount"]
    last = (state.data.get("liujie_last") or {}) if state is not None else {}
    ranked = last.get("ranked") or []
    faction = fallback_faction
    if effective == "follow":
        # 老随机路径也遵守 A：直接跟上一场榜首（对家押走了才退次优）
        follow = liujie_last_winner(state) or (ranked[0].get("faction") if ranked else None)
        if follow in FACTION_FULL and follow not in peer_set:
            return "应援%s#%d" % (FACTION_FULL[follow], amount), FACTION_FULL[follow], amount
    candidates = [r.get("faction") for r in ranked[1:3] if r.get("faction") in FACTION_FULL]
    if winner:
        candidates = [f for f in candidates if f != winner]
    if peer_set:
        # 旧随机策略也要避开对家（VM）今天押过的组
        avoid_peer = [f for f in candidates if f not in peer_set]
        candidates = avoid_peer or candidates
        if faction[:1] in peer_set:
            faction = FACTION_FULL[candidates[0]] if candidates else faction
    if len(ranked) >= 3 and candidates:
        faction = FACTION_FULL[random.choice(candidates)]
    if (winner and faction[:1] == winner) or (peer_set and faction[:1] in peer_set):
        # 双保险：预测/兜底算出榜首或对家阵营时，从其余组里换一个
        others = [f for f in FACTION_FULL if f != winner and f not in peer_set]
        if not others:
            others = [f for f in FACTION_FULL if f != winner]
        faction = FACTION_FULL[random.choice(others)]
    return "应援%s#%d" % (faction, amount), faction, amount


def backfill_liujie_winner(cfg, state):
    """服务重启后 state 里没记过榜首时，从 liujie.jsonl 最近一场补上（幂等）。

    旧版解析器读不出「23.20亿」这种积分，历史台账里 ranked 全是空；
    新版 read_liujie_rounds 会从 blob 重算，让重启后的第一场应援也能排除榜首。
    """
    data = getattr(state, "data", None)
    if data is None:
        return None
    if (data.get("liujie_last_winner") or {}).get("faction") in FACTION_FULL:
        return None
    ranked = (data.get("liujie_last") or {}).get("ranked") or []
    if ranked and ranked[0].get("faction") in FACTION_FULL:
        return None  # 旧 state 有排名，liujie_last_winner() 已能从 ranked[0] 取到
    for row in read_liujie_rounds(cfg, limit=30):
        first = row.get("first") or {}
        if first.get("faction") in FACTION_FULL:
            ts = str(row.get("ts") or "")
            state.data["liujie_last_winner"] = {
                "faction": first["faction"],
                "name": FACTION_FULL[first["faction"]],
                "score": first.get("score"),
                "ts": ts,
                "date": ts[:10],
                "source": "ledger",
            }
            if not ranked:
                # 完整排名也一起补：重启后第一场应援就能按第 2/3 名选阵营，
                # 而不是只能退回固定兜底阵营
                state.data["liujie_last"] = {
                    "date": ts[:10],
                    "ranked": row.get("ranked") or [],
                    "first": first,
                    "source": "ledger",
                }
            state.save()
            record(cfg, "liujie_winner_backfill", faction=first["faction"], ts=ts)
            return first
    return None


def parse_support_reply(blob):
    """「我的阵营」回复 → supported / unsupported / None（读不出）。

    官方说明：已应援显示本轮应援阵营与累计金币；未应援本轮则提示未应援。
    用户 2026-11-20 补充：回复里显示「应援」（已应援）就不用再应援。
    读不出返回 None：应援可追加不可换阵，宁可漏押一天也不双押。
    """
    if not blob:
        return None
    compact = blob.replace(" ", "")
    if "未应援" in compact or "末应援" in compact:  # 末=未 的 OCR 容错
        return "unsupported"
    if "已应援" in compact or "己应援" in compact:  # 己=已 的 OCR 容错
        return "supported"
    if "应援" in compact and ("阵营" in compact or "累计" in compact or "金币" in compact):
        return "supported"
    return None


SUPPORT_CUM_RE = re.compile(r"累计应援金币[：:]?\s*(\d[\d,]*(?:\.\d+)?)\s*([万亿])?")


def parse_support_cumulative(blob):
    """「我的阵营」→ 本次累计应援金币（int）；读不出返回 None。

    只读核对用：日志里出现过「应援巫族#10000000」被记为 sent，但游戏是否真的收下
    无从判断。把游戏自己的累计数记进台账，就能看出那笔钱有没有到账，不写 state。
    """
    if not blob:
        return None
    m = SUPPORT_CUM_RE.search(blob.replace(" ", ""))
    if not m:
        return None
    n = float(m.group(1).replace(",", ""))
    return int(n * {"万": 10000, "亿": 100000000}.get(m.group(2), 1))


def parse_support_faction(blob):
    """已应援回复里解析已押阵营单字（神/佛/道/巫/妖/龙），读不出返回 None。

    可追加不可换阵：追加必须押同一阵营，解析不出宁可不追加。
    优先锚「阵营:」后面的字（实测「当前所属阵营:未应援」格式），
    读不到再取第一个阵营词（容错 OCR 丢冒号）。
    """
    if not blob:
        return None
    compact = blob.replace(" ", "")
    m = re.search(r"阵营[：:]?([神佛道巫妖龙])", compact)
    if m:
        return m.group(1)
    m = FACTION_RE.search(compact)
    return m.group(1) if m else None


def in_time_spans(spans, now=None):
    """HH:MM 时段列表（如 ["08:00-22:50"]）是否包含当前时刻；支持跨零点。"""
    now = now or datetime.now()
    minutes = now.hour * 60 + now.minute
    for span in spans or []:
        start, end = span.split("-")
        s, e = safety.parse_hhmm(start), safety.parse_hhmm(end)
        if s <= e:
            if s <= minutes < e:
                return span
        elif minutes >= s or minutes < e:
            return span
    return None


def snapshot(cfg, win, tag):
    day = datetime.now().strftime("%Y%m%d")
    out_dir = os.path.join(cfg.state_dir, "shots", day)
    os.makedirs(out_dir, exist_ok=True)
    name = "%s-%s.png" % (datetime.now().strftime("%H%M%S"), tag)
    path = os.path.join(out_dir, name)
    capture.save_png(capture.capture(win), path)
    return path


# 微信窗口整个消失时尝试 Dock 还原的时间戳（每分钟最多一次）
_REOPEN_STATE = {"at": 0.0}


def prepare(cfg, state, pin=True):
    """取窗口也走同一把轮转锁：pin_window / Dock 还原会移动窗口、抢前台，
    不能和另一个任务正在进行的截图、点击、读回复交错。锁可重入，已经在
    事务里调用 prepare 的路径（秘境 _type 等）不受影响。"""
    with act.SEND_LOCK:
        return _prepare_unlocked(cfg, state, pin)


def _prepare_unlocked(cfg, state, pin=True):
    try:
        win = capture.find_window(cfg)
    except capture.WindowNotFound:
        if not cfg.window.get("restore_if_minimized", True):
            raise
        aliases = capture.owner_aliases(cfg)
        # 2026-12-07 用户要求：最小化就自己切回来，不要干等用户。
        # 先激活 App + 取消最小化（快，不依赖 Dock 图标），再试 Dock 还原；
        # 每次还原后短重试几次 find_window，避免刚还原还没上屏就判失败。
        win = None
        for attempt in (0, 1):
            ok, msg = capture.reveal_window(aliases)
            record(cfg, "restore_window", ok=ok, detail="reveal: " + msg)
            for _ in range(4):
                time.sleep(0.5)
                try:
                    win = capture.find_window(cfg)
                    break
                except capture.WindowNotFound:
                    continue
            if win is not None:
                break
            if capture.find_offscreen_twin(aliases) is not None:
                continue
            # 窗口整个消失（点关闭/藏进托盘）：走 Dock 还原，每分钟最多一次
            if time.time() - float(_REOPEN_STATE.get("at") or 0) < 60:
                break
            _REOPEN_STATE["at"] = time.time()
            ok, msg = capture.restore_via_dock(aliases)
            record(cfg, "restore_window", ok=ok, detail=msg)
            for _ in range(4):
                time.sleep(0.5)
                try:
                    win = capture.find_window(cfg)
                    break
                except capture.WindowNotFound:
                    continue
            if win is not None:
                break
        if win is None:
            raise
    img = capture.capture(win)
    scale = capture.pixel_scale(win, img)
    rect = cfg.window.get("pin_rect")
    if pin and rect:
        ok, msg = capture.pin_window(win, rect)
        if not ok:
            record(cfg, "pin_skipped", reason=msg)
        win = capture.find_window(cfg)
        img = capture.capture(win)
        scale = capture.pixel_scale(win, img)
    # 会话列表宽度是固定点数，窗口宽度和量 regions 时差太多会让比例失真
    if rect and win.width and abs(win.width - float(rect["width"])) / float(rect["width"]) > 0.05:
        record(
            cfg,
            "geometry_drift",
            width=win.width,
            expected=rect["width"],
            hint="窗口宽度和 pin_rect 差超过 5%%，regions 比例可能错位；授予辅助功能权限让 pin 生效，或重新量 regions。",
        )
    return win, img, scale


def task_command(cfg, task, state=None):
    if task.get("jiuzhou_random"):
        pick = jiuzhou_random_pick(state)
        return pick[1] if pick else ""
    if task.get("liujie_action") == "support":
        if state is not None:
            text, _, _ = liujie_support_command(cfg, state)
            return text
        lj = cfg.liujie
        return "应援%s#%d" % (normalize_faction_name(lj.get("faction", "妖族")),
                             int(lj.get("amount", 1000000)))
    return task["command"]


def effective_tasks(cfg, state):
    """config 任务 × 网页控制台覆盖（enabled 开关、at 时间、slots 等）合并后的任务表。"""
    overrides = state.data.get("task_cfg") or {}
    out = []
    for task in cfg.tasks:
        t = dict(task)
        ov = overrides.get(task["name"]) or {}
        t["enabled"] = bool(ov.get("enabled", task.get("enabled", True)))
        t["at_override"] = "at" in ov
        if t["at_override"]:
            t["at"] = [str(x) for x in (ov.get("at") or [])]
        t["slots"] = ov.get("slots")  # 阵法升级槽位顺序覆盖；None=没覆盖，回退 config
        # 一键觉醒阵灵的页面覆盖（序号/数量/库存/进度阈值）；None=回退 config
        for key in ("awaken_slots", "awaken_count", "awaken_min_stock", "awaken_max_progress"):
            t[key] = ov.get(key)
        t["strengthen_slots"] = ov.get("strengthen_slots")  # None=回退 equip_strengthen.slots
        t["equip_slots"] = ov.get("equip_slots")  # 装备升级勾选序号；None=回退 config equip.slots
        # 灵植园页面覆盖（2026-12-15 用户：种什么/购买种子/种几块地要能配）；
        # None=回退 config.yaml 的 garden 段
        for key in ("plant", "tier", "seed_buy", "seed_qty", "plant_lands"):
            t[key] = ov.get(key)
        out.append(t)
    return out


def _window_open_ts(task, now_ts):
    """该任务当前/下一个尚未结束窗口的 (open_ts, close_ts)（epoch 秒）；无窗口返回 None。
    扫今天+明天足够覆盖调度；支持跨零点窗口（如 20:00-00:00）。"""
    spans = task.get("window") or []
    if not spans:
        return None
    dt = datetime.fromtimestamp(now_ts)
    base = datetime(dt.year, dt.month, dt.day)
    best = None
    for day_offset in (0, 1):
        day_base = base + timedelta(days=day_offset)
        for span in spans:
            try:
                start, end = span.split("-")
                s, e = safety.parse_hhmm(start), safety.parse_hhmm(end)
            except (ValueError, AttributeError):
                continue
            open_ts = (day_base + timedelta(minutes=s)).timestamp()
            if s <= e:
                close_ts = (day_base + timedelta(minutes=e)).timestamp()
            else:
                close_ts = (day_base + timedelta(days=1, minutes=e)).timestamp()
            if close_ts <= now_ts:
                continue
            if best is None or open_ts < best[0]:
                best = (open_ts, close_ts)
        if best is not None:
            break
    return best


def _pending_window_task(cfg, state, now_ts):
    """最近一个「启用、且本窗口尚未首 fire」的窗口任务，返回 (open_ts, close_ts, task)。
    已在本窗口发过的（last_fire >= open_ts）交回 interval 节奏，不抢占；
    供 run_loop 在窗口开启时优先执行、并在开窗前短暂让路，保证整点立即发。
    非当天活动日的周常任务（如周六的周日 letai_a）不参与抢占，否则会把当天
    真正到点的任务挤掉。"""
    best = None
    weekday = datetime.fromtimestamp(now_ts).weekday()
    for t in effective_tasks(cfg, state):
        if not t.get("window") or t.get("enabled") is False:
            continue
        weekdays = t.get("weekdays")
        if weekdays is not None and weekday not in [int(x) for x in weekdays]:
            continue
        span = _window_open_ts(t, now_ts)
        if span is None:
            continue
        open_ts, close_ts = span
        lf = state.last_fire(t["name"])
        if lf is not None and lf >= open_ts:
            continue
        if best is None or open_ts < best[0]:
            best = (open_ts, close_ts, t)
    return best


def find_effective(cfg, state, name):
    for task in effective_tasks(cfg, state):
        if task["name"] == name:
            return task
    return None


# ---- 回复解析：阵法 / 乾天阵材料 / 黑市 / 角色 ----

ZHENFA_MARKS = ("乾", "兑", "离", "震", "巽", "坎", "艮", "坤", "生门", "开门")
_ZHENFA_MARK_RE = "|".join(ZHENFA_MARKS)
_ZHENFA_PIECE_RE = re.compile(
    r"([\u4e00-\u9fff]{3,8})(%s)[•.·]?(?:(\d+)级|(未刻画|尚未刻画|未激活))"
    % _ZHENFA_MARK_RE
)
# 2026-12-13 用户（飞龙在天面板）：槽位固定顺序，1 武器、2 头盔 … 10 披风。
# 旧解析靠「名字+卦位」顺序数序号，未刻画的槽位没有卦位会整行跳过，
# 序号随之错位（甚至把「还有 9 件未刻画」误判成全部刻完）。
ZHENFA_SLOT_NAMES = {
    "武器": 1, "头盔": 2, "衣甲": 3, "裤子": 4, "鞋子": 5,
    "手套": 6, "项链": 7, "戒指": 8, "腰带": 9, "披风": 10,
}
# OCR 常见变体（实测「腰带」会被读成「搜帝」）
ZHENFA_SLOT_ALIASES = {"搜帝": 9, "腰袋": 9, "項鏈": 7, "头盔": 2}
_ZHENFA_LABEL_RE = re.compile(
    r"(%s)[：:]" % "|".join(sorted(list(ZHENFA_SLOT_NAMES) + list(ZHENFA_SLOT_ALIASES),
                                 key=len, reverse=True)))
_ZHENFA_GAP_RE = re.compile(
    r"(%s)应为(%s)" % ("|".join(sorted(list(ZHENFA_SLOT_NAMES) + list(ZHENFA_SLOT_ALIASES),
                                       key=len, reverse=True)), _ZHENFA_MARK_RE))


def _zhenfa_slot_of(label):
    return ZHENFA_SLOT_NAMES.get(label) or ZHENFA_SLOT_ALIASES.get(label)


def parse_zhenfa_gaps(blob):
    """「缺口」段：· 头盔应为兑（当前未刻画）→ [{slot:2, name:头盔, mark:兑}]。

    2026-12-13 用户（飞龙在天）：这版面板只有缺口段给出卦位，身上刻画未刻画的
    槽位不带卦位，必须靠这里拿到「刻画#2#兑」这样的参数。"""
    compact = (blob or "").replace(" ", "").replace("\u3000", "")
    out = {}
    for label, mark in _ZHENFA_GAP_RE.findall(compact):
        slot = _zhenfa_slot_of(label)
        if slot and slot not in out:
            out[slot] = {"slot": slot, "name": label, "mark": mark}
    return [out[s] for s in sorted(out)]


def parse_zhenfa(blob):
    """「我的阵法」→ 已激活套装、生效等级、每件装备的刻画与等级。

    2026-12-13：改为按「武器/头盔/…/披风：」标签切段定位序号，未刻画的槽位
    也照常进列表（mark 可能为空，由缺口段补），避免序号错位。"""
    compact = (blob or "").replace(" ", "").replace("\u3000", "")
    out = {"pieces": []}
    m = re.search(r"已激活[：:]?([\u4e00-\u9fff]{2,4}阵)[•.·]?([\u4e00-\u9fff]{2,8})生效等级\s*(\d+)", compact)
    if m:
        out["set"] = "%s•%s" % (m.group(1), m.group(2))
        out["set_level"] = int(m.group(3))
    hits = [(mm.start(), mm.end(), mm.group(1)) for mm in _ZHENFA_LABEL_RE.finditer(compact)]
    for i, (start, end, label) in enumerate(hits):
        slot = _zhenfa_slot_of(label)
        if not slot:
            continue
        seg = compact[end:hits[i + 1][0] if i + 1 < len(hits) else len(compact)]
        seg = seg.split("缺口")[0].split("未激活")[0]
        carved = not re.search(r"未刻画|尚未刻画|未激活", seg)
        pm = re.search(r"([\u4e00-\u9fff]{2,12}?)(%s)[•.·]?(\d+)级" % _ZHENFA_MARK_RE, seg)
        raw = re.sub(r"(未刻画|尚未刻画|未激活).*$", "", seg)
        name = ""
        if pm:
            name = pm.group(1)
        else:
            nm = re.match(r"([\u4e00-\u9fff]{2,12})", raw)
            name = nm.group(1) if nm else ""
            # 未刻画行可能是「名字+卦位」（如 精卫衔石链乾 未刻画）：尾部卦位不算名字
            for mk in sorted(ZHENFA_MARKS, key=len, reverse=True):
                if name.endswith(mk):
                    name = name[:-len(mk)]
                    break
        mark = pm.group(2) if pm else None
        if mark is None and not carved:
            mm = re.search(_ZHENFA_MARK_RE, raw)
            mark = mm.group(0) if mm else None
        out["pieces"].append({
            "slot": slot,
            "name": name,
            "mark": mark,
            "level": int(pm.group(3)) if pm else 0,
            "carved": carved,
        })
    out["pieces"].sort(key=lambda p: p["slot"])
    if not out["pieces"]:
        # 兼容旧格式（没有槽位标签、仅「名字+卦位+等级」连排）
        for idx, pm in enumerate(_ZHENFA_PIECE_RE.finditer(compact), start=1):
            name, mark, lv, uncarved = pm.groups()
            out["pieces"].append({
                "slot": idx, "name": name, "mark": mark,
                "level": int(lv) if lv else 0, "carved": not uncarved,
            })
    return out


def parse_zhenfa_carve_hint(blob):
    """升级失败提示里的补刻指令：尚未刻画，请先【刻画#N#X】。"""
    compact = blob.replace(" ", "")
    if "未刻画" not in compact and "尚未刻画" not in compact:
        return None
    m = re.search(r"刻画#(\d{1,2})#(%s)" % _ZHENFA_MARK_RE, compact)
    if not m:
        return None
    slot = int(m.group(1))
    if not 1 <= slot <= 10:
        return None
    return {"slot": slot, "mark": m.group(2)}


def parse_qiantian(blob):
    """「乾天阵材料」→ 基础/稀有/核心/阵灵 各材料的持有量。"""
    compact = blob.replace(" ", "")
    out = {"sections": {}}
    cur = None
    for seg in re.split(r"(基础|稀有|核心|阵灵)[：:]", compact):
        seg = seg.strip()
        if seg in ("基础", "稀有", "核心", "阵灵"):
            cur = seg
            out["sections"].setdefault(seg, {})
        elif cur:
            for name, n in re.findall(r"([\u4e00-\u9fff]{2,8})[×xX](\d+)", seg):
                out["sections"][cur][name] = int(n)
    return out


def parse_heishi(blob):
    """「黑市」→ 求购单列表 [{id, item, qty, price_wan}]（神兽魂）。"""
    compact = blob.replace(" ", "")
    offers = []
    for bid, item, qty, price in re.findall(
        r"[\[［](\d{6})[\]］]([\u4e00-\u9fff]{2,6})[（(](\d+)[)）](\d+)万", compact
    ):
        offers.append({"id": bid, "item": item, "qty": int(qty), "price_wan": int(price)})
    return offers


def parse_role(blob):
    """「角色」→ 等级/金币/战力等。

    2026-12-03 修正：「进入副本」回执里同时有「推荐等级:101~110」和「你的等级:106」，
    旧正则先命中「推荐等级」→ 把 106 级读成 101 级（108 级读成 101），
    110 级会被算成第 10 层而不是第 11 层。必须优先「你的等级」。
    """
    out = {}
    # 2026-12-19「飞龙在天2」角色回执是带 emoji 的分行排版（⭐ 等级：102 / 💰 金币...），
    # OCR 可能读丢冒号或把全角空格读成空白 → 统一去掉所有空白，冒号可选。
    b = re.sub(r"\s+", "", blob or "")
    m = re.search(r"你的等级[：:]?(\d+)", b) or re.search(r"(?<!推荐)等级[：:]?(\d+)", b)
    if m:
        out["level"] = int(m.group(1))
    m = re.search(r"金币[：:]?([\d,]+)", b)
    if m:
        out["gold"] = int(m.group(1).replace(",", ""))
    m = re.search(r"战力[：:]?([\d,]+)", b)
    if m:
        out["power"] = int(m.group(1).replace(",", ""))
    m = re.search(r"经验[：:]?([\d.]+)亿/([\d.]+)亿", b)
    if m:
        out["exp"], out["exp_max"] = float(m.group(1)), float(m.group(2))
    return out


def parse_equip(blob):
    """「装备」→ [{slot, stat, spirit, progress}]；回复太长时只解析可见部分。

    实测格式（OCR 有噪声）：【1】×【刑天断首刃】等级lv.105(攻击)lv.2强化lv.54a天罡阵灵53%
    spirit/progress 是觉醒进度（百分比），OCR 可能读不出——读不到时置 None，不代表没有。
    """
    compact = blob.replace(" ", "")
    pieces = []
    for m in re.finditer(r"[【\[［](\d{1,2})[】\]］]", compact):
        slot = int(m.group(1))
        nxt = re.search(r"[【\[［](\d{1,2})[】\]］]", compact[m.end():])
        seg = compact[m.end():m.end() + nxt.start()] if nxt else compact[m.end():]
        stat = None
        sm = re.search(r"[（(]([\u4e00-\u9fff]{1,4})[)）]", seg)
        if sm:
            stat = sm.group(1)
        spirit, progress = None, None
        pm = re.search(r"([\u4e00-\u9fff]{2,6}阵灵)(\d{1,3})%", seg)
        if pm:
            spirit, progress = pm.group(1), int(pm.group(2))
        if stat or spirit:
            pieces.append({"slot": slot, "stat": stat, "spirit": spirit, "progress": progress})
    return pieces


RE_BAG_SPIRIT = re.compile(r"([\u4e00-\u9fff]{2,6}阵灵)[^0-9]{0,8}(\d{1,4})")


def parse_bag_strengthen_stones(blob):
    """「背包#强化石」→ 专属强化石数量；读不出返回 None，不给强化流程猜数量。

    实测背包回复：「[11]强化石(7) [19】专属强化石(1) 背包已使用72/130」。
    强化回执里同样带「专属强化石」字样（「所需道具：专属强化石×54」「背包持有：
    专属强化石×3」），旧实现按全文最大数字取值，会把「所需道具」当成持有量——
    背包只剩 3 颗却按 34 次去发强化，整轮失败刷屏。现在强化回执整块不采信，
    「所需道具」后面的数字也一律跳过。
    """
    s = ocr.normalize(blob or "")
    if not s:
        return None
    if any(k in s for k in ("专属一键强化", "强化失败", "所需道具", "数量不足")):
        return None
    found = False
    count = 0
    for m in re.finditer(r"专属强化石[^0-9]{0,4}(\d{1,6})", s):
        if "所需道具" in s[max(0, m.start() - 10):m.start()]:
            continue
        found = True
        if s[m.end():m.end() + 1] in ("万", "金", "元", "银", "铜", "两", "%"):
            continue
        count = max(count, int(m.group(1)))
    if found:
        return count
    if "专属强化石" in s:
        return None
    # 明确回复了背包/普通强化石，但没有专属强化石，就是持有 0 个。
    if any(k in s for k in ("背包", "强化石", "未找到", "没有")):
        return 0
    return None


STRENGTHEN_REPLY_KEYS = ("专属一键强化", "数量不足", "强化失败", "所需道具")


def strengthen_reply_short_of_stones(blob):
    """强化回执提示强化石不够（数量不足/强化失败/所需道具）时返回 True。"""
    s = ocr.normalize(blob or "")
    return any(k in s for k in ("数量不足", "强化失败", "所需道具"))


def allocate_strengthen_counts(stones, slots):
    """按优先级平均分配强化石；余数从第一优先级开始每件多分 1 个。"""
    slots = [int(s) for s in dict.fromkeys(slots) if 1 <= int(s) <= 14]
    if stones is None or stones <= 0 or not slots:
        return []
    base, extra = divmod(int(stones), len(slots))
    return [(slot, base + (1 if i < extra else 0))
            for i, slot in enumerate(slots) if base + (1 if i < extra else 0) > 0]


def parse_bag_spirits(blob):
    """「背包 阵灵」→ {阵灵名: 持有数量}；数量读不出就不记（绝不猜）。

    实测背包列表与通行令同格式：「[113]天罡阵灵(25)」「泽海阵灵×8」；
    价格（25万金币）不算持有量。同一阵灵出现多行时取最大值，避免翻页
    造成的重复行把数量读小。
    """
    s = ocr.normalize(blob or "")
    if not s or "阵灵" not in s:
        return {}
    out = {}
    for m in RE_BAG_SPIRIT.finditer(s):
        name, num = m.group(1), m.group(2)
        tail = s[m.end():m.end() + 1]
        if tail in ("万", "金", "元", "银", "铜", "两", "%"):
            continue          # 价格/售价/觉醒百分比，不是持有量
        n = int(num)
        if n > 9999:
            continue
        out[name] = max(out.get(name, 0), n)
    return out


def parse_paiwei(blob):
    """「排位」回复 → {rank, blood, settled, targets: [{rank, name, power?}]}。

    2026-12-16 实测（挑战期，真实回执）：
        @龙霸天 ======我的排位====== 🏆名次：207 💖血量：181775.00
        ⚔可选：第187–206名挑战（前方最多20名）
        #187 【安琪】🔥608457 …
    旧解析要求「名次…N名」且战力必须带「战力：」前缀，真实回执里名次后面
    没有「名」字、战力前面是 🔥 表情 → 名次和战力全读不出，排位永远跳过。
    现在按 #N 把整块切开逐条解析：名次去掉「名」的要求，战力取该条里最后
    一串 4 位以上数字（🔥/战力 前缀都兼容），血量单独取一份。
    """
    text = blob or ""
    out = {"rank": None, "blood": None, "settled": False, "targets": []}
    m = re.search(r"(?:最终名次|当前名次|名次|排名)[：:]?\s*第?\s*(\d+)", text)
    if m:
        out["rank"] = int(m.group(1))
    mb = re.search(r"(?:血量|生命)[：:]?\s*(\d+(?:\.\d+)?)", text)
    if mb:
        out["blood"] = int(float(mb.group(1)))
    out["settled"] = "已结算" in text or "最终名次" in text
    for chunk in re.split(r"(?=#\d{1,4})", text):
        m = re.match(r"\s*#(\d{1,4})", chunk)
        if not m:
            continue
        rest = chunk[m.end():]
        t = {"rank": int(m.group(1))}
        nm = re.search(r"[【\[［]([^】\]］]{1,12})[】\]］]", rest)
        if nm:
            t["name"] = nm.group(1)
        pw = re.findall(r"\d{4,}", rest)
        if pw:
            t["power"] = int(pw[-1])
        # 只有编号没有名字/战力（定榜榜单里 #4、#13 这种空条目）直接跳过
        if "name" not in t and "power" not in t:
            continue
        out["targets"].append(t)
    return out


def classify_paiwei_reply(blob):
    """排位战斗回复 → win / lose / undecided / unknown。

    2026-12-16 实测格式（用户贴的真实回执）：
        ======战斗详情====== 『龙霸』🆚『屿🏝』 ⚔第3刀：伤害0 …
        💖你已阵亡，气血已自动回满
        ======排位结果====== ❌失败！被防守方反击致死，防守方回满，排名不变
    关键词兜底：阵亡/失败→lose，击败/排名上升→win，未分胜负→undecided。
    """
    if not blob:
        return "unknown"
    if "不能挑战自己" in blob:
        # 用户 2026-12-17：这条说明上一轮其实打成功了（该名次已是我们自己），
        # 由 _run_paiwei 记成功、重取榜单后按新名次-20 继续。
        return "self"
    if any(k in blob for k in ("未分胜负", "胜负未分", "难分", "僵持", "可更换", "继续挑战")):
        return "undecided"
    if any(k in blob for k in ("阵亡", "你被", "落败", "败北", "挑战失败")):
        return "lose"
    if any(k in blob for k in ("获胜", "胜利", "击败", "击杀", "排名上升", "名次上升", "胜出")):
        return "win"
    return "unknown"


BOSS_SKILLS = {"a": "神威斩", "q": "天帝之怒", "w": "神恩浩荡", "e": "天道裁决"}


def classify_boss_status(blob):
    """「世界boss」查询/召唤回复 → alive / dead / None（读不出）。

    实测格式：
    - 召唤成功：…【龙霸天】成功召唤出全域强敌【每日魔王】…boss生命:10000000/10000000
      …本群今日剩余召唤:99/100 召唤冷却1小时…
    - 存活查询：群内boss战进行中 【每日魔王】 生命:4868589/10000000 发送【boss#a】…
    - 已死/冷却中：含 击杀/阵亡/召唤冷却 等字样。
    召唤回复自带「击杀奖励池」「未击杀则boss消失」，所以先判 alive 再判 dead。
    """
    if not blob:
        return None
    compact = blob.replace(" ", "")
    if any(k in compact for k in ("成功召唤出", "召唤出", "boss生命", "进行中", "剩余召唤", "参与")):
        return "alive"
    if any(k in compact for k in ("击杀", "阵亡", "召唤冷却", "冷却中", "消失")):
        return "dead"
    return None


RE_BOSS_SUMMON_LEFT = re.compile(
    r"剩余\s*(?:(\d{1,2})\s*小时)?\s*(?:(\d{1,3})\s*分)?\s*(?:(\d{1,3})\s*秒)?")


def parse_boss_summon_left(blob):
    """「世界boss」召唤冷却回执 → 剩余秒数；读不出返回 None。

    2026-12-09 实测：`世界boss召唤冷却中,剩余1分23秒`。旧逻辑把它当「已死」
    直接等 summon_min(30 分钟)，冷却几分钟就过了却一直不召唤。
    """
    if not blob:
        return None
    compact = blob.replace(" ", "").replace("\u3000", "")
    if "召唤冷却" not in compact and "冷却中" not in compact:
        return None
    m = RE_BOSS_SUMMON_LEFT.search(compact)
    if not m:
        return None
    hh, mm, ss = m.group(1), m.group(2), m.group(3)
    if hh is None and mm is None and ss is None:
        return None
    return int(hh or 0) * 3600 + int(mm or 0) * 60 + int(ss or 0)


def parse_boss_hit(blob):
    """boss#a/q/w/e 战斗回复 → {status: alive|dead, hp?, hp_max?} 或 None。

    实测格式：…【神威斩】造成 274970 点伤害！…敌人：9725030/10000000 你：157770/157770…
    boss 已死时 boss#X 不回复 boss 战内容（读到的是别的消息/状态文本）→ None。
    2026-11-27：轮回boss 是独立任务（凌晨流水线发 轮回boss#N），世界boss 与它
    互不相关。群里任何轮回boss 消息（战斗进行中/被击败/奖励池）都一律返回
    None，让世界boss 转查询重探，绝不因轮回boss 的文字停打。
    """
    if not blob:
        return None
    compact = blob.replace(" ", "")
    if "轮回boss" in compact:
        return None  # 轮回boss 是独立任务，与世界boss 无关 → 转查询重探
    # 2026-12-15 实测击杀回执用的是「被击败」+「群内boss战已结束」，旧逻辑只认
    # 击杀/阵亡/已死 → 击杀那一轮被当成 alive（同一块里也有「造成伤害」），
    # boss 死后脚本还以为活着，继续在原群空发 boss#a/q/w/e，被机器人回
    # 「世界 BOSS 需在召唤它的群内战斗」才转群。
    if any(k in compact for k in ("击杀", "阵亡", "已死", "被击败", "boss战已结束")):
        return {"status": "dead"}
    m = re.search(r"(?:敌人|boss生命|生命)[：:](\d+)/(\d+)", compact)
    if m:
        return {"status": "alive", "hp": int(m.group(1)), "hp_max": int(m.group(2))}
    if "造成" in compact and "伤害" in compact:
        return {"status": "alive"}
    return None


WORLDBOSS_REPLY_HINTS = ("世界boss", "boss累计伤害", "boss生命", "每日魔王", "群内boss战")


def _is_worldboss_attack_reply(blob):
    """只收世界 BOSS 战报/拒回；采集、称号和其他战斗播报一律排除。"""
    compact = ocr.normalize(blob or "")
    if not compact or "轮回boss" in compact:
        return False
    return parse_boss_not_in_group(compact) or any(k in compact for k in WORLDBOSS_REPLY_HINTS)


def parse_boss_not_in_group(blob):
    """攻击 boss#a/q/w/e 的回复 → True 表示「本群没有召唤 boss」。

    2026-11-23 实测（用户截图）：本群没 boss 时发 boss#a/q，机器人回：
      「世界 BOSS 需在召唤它的群内战斗，请回到该群使用【boss#a】或【boss#q/w/e】」
    这种回复不是战斗、也不是击杀，而是拒绝：boss 在别的群召唤的，本群没有。
    此时必须自己发「世界boss」召唤一个，不能一直空发 boss#a/q 被拒。
    """
    if not blob:
        return False
    compact = blob.replace(" ", "").replace("\u3000", "")
    keys = ("需在召唤它的群内战斗", "需在召唤它的群", "请回到该群使用",
            "需在召唤该群", "不是召唤它的群", "未召唤世界boss", "没有召唤世界boss")
    return any(k in compact for k in keys)


def parse_skill_board(blob, now=None):
    """「技能」/ 技能连发回复 → {a/q/w/e: bool}，哪些技能能放。

    实测面板（用户 2026-11-20 核实）：
    =====我的技能=====
    【神威斩】可用
    【天帝之怒】100/338
    【神恩浩荡】300/538
    【天道裁决】500/938
    【回血】可用
    ——数字是技能数值不是冷却（用户原话：这个表示所有技能可用）。

    2026-11-23 用户新增：技能带「cd:HH:MM:SS」=冷却中不可用（墙钟时间，
    到点即好）。实测 boss# 技能回复会附面板：
    =====我的技能=====【神威斩】cd:00:26:44【天帝之怒】cd:00:26:50…
    判定：名字后跟「cd:墙钟」且未到点=不能放；到点/「可用/可以」=能放；
    跟 X/Y 且 Y>=X=能放；Y<X=不能放；技能不在面板=未知，按能放处理
    （2026-12-04 用户：面板 OCR 残缺时不能只剩 a，q/w/e 也要能出手；
    真在冷却的交给秘境+世界boss 共用池挡住，放空再写回池子）。
    """
    ready = {}
    if not blob:
        return ready
    now = now if now is not None else time.time()
    tm = time.localtime(now)
    now_sod = tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec
    compact = blob.replace(" ", "")
    for key, name in BOSS_SKILLS.items():
        i = compact.find(name)
        if i < 0:
            # 面板里没读到该技能=未知，不判死；判 False 会让 q/w/e 在
            # 面板 OCR 残缺时整场只剩 a 能发（用户 2026-12-04）。
            ready[key] = True
            continue
        window = compact[i:i + 24]
        # cd:HH:MM:SS（OCR 常把 : 读成其它分隔符，与争霸面板同款宽松匹配）
        mcd = re.search(r"[Cc][Dd]\D{0,3}(\d{1,2})\D(\d{1,2})\D(\d{1,2})", window)
        mok = re.search(r"可用|可以", window)
        mnum = re.search(r"(\d+)[/／](\d+)", window)
        if mcd and (mok is None or mcd.start() < mok.start()):
            sod = int(mcd.group(1)) * 3600 + int(mcd.group(2)) * 60 + int(mcd.group(3))
            ready[key] = sod <= now_sod   # 墙钟已过=冷却好了
        elif mok:
            ready[key] = True
        elif mnum:
            ready[key] = int(mnum.group(2)) >= int(mnum.group(1))
        else:
            ready[key] = False
    return ready


RE_HP = re.compile(r"(?:生命|血量|气血|HP)[：: ]*(\d+)[/／](\d+)")


def parse_hp(blob):
    """「状态」回复 → (当前血量, 上限)；读不出返回 None。

    用户 2026-11-20：「状态」可以查询血量，血量低可以用「回血」回血。
    「属性」回复里的 `生命：157770/157770` 同格式，OCR 常漏字所以多认几个键。
    """
    if not blob:
        return None
    m = RE_HP.search(blob.replace(" ", ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


RE_HEAL_CD_AT = re.compile(r"技能冷却[：:]\s*(\d{1,2})[:：](\d{2})[:：](\d{2})")


def parse_heal_cd_at(blob, now=None):
    """「回血成功162770/162770 技能冷却：07:29:00」→ 冷却到点的 Unix 时间戳。

    用户 2026-11-27 截图确认：这行的 07:29:00 是墙钟（跟争霸面板 cd:HH:MM:SS
    同一写法），表示 07:29 才能再回血，不是「还剩 7 小时 29 分」。
    已经过去的时间按「明天这一刻」顺延，避免把昨天/上午的到点当成刚结束；
    读不出返回 None，调用方退回本地 heal_cd_sec 兜底。
    """
    if not blob:
        return None
    m = RE_HEAL_CD_AT.search(blob.replace(" ", ""))
    if not m:
        return None
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if hh > 23 or mm > 59 or ss > 59:
        return None
    now = now or time.time()
    lt = time.localtime(now)
    try:
        cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, ss, 0, 0, -1))
    except (OverflowError, ValueError):
        return None
    if cand <= now - 60:      # 到点已过 → 顺延到明天
        cand += 86400
    return cand


RE_BOSS_QUOTA = re.compile(r"(?:进攻|召唤)[:：\s]*(\d+)\s*/\s*(\d+)")


def parse_boss_quota(blob):
    """「状态」回复 → (今日已进攻/召唤场次, 每日上限)；读不出返回 None。

    实测：`世界boss:今日已进攻1/24场`。用户 2026-12-05：24/24 后当日停止
    世界boss技能攻击；状态后续读不出时也沿用已保存的满额状态。
    """
    if not blob:
        return None
    m = RE_BOSS_QUOTA.search(blob.replace(" ", ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


RE_XP_LEFT = re.compile(r"剩余(\d+)小时(?:(\d+)分钟)?|剩余(\d+)分钟|剩余(\d+)天(?:(\d+)小时)?")


def parse_xp_left(blob):
    """「状态」回复 → 双倍经验卡剩余分钟数；读不出返回 None。

    实测：`双倍经验卡生效中(剩余113小时21分钟)`。0 分钟也算读出了（刚到期）。
    """
    if not blob:
        return None
    b = blob.replace(" ", "")
    m = RE_XP_LEFT.search(b)
    if not m:
        return None
    if m.group(1):
        return int(m.group(1)) * 60 + int(m.group(2) or 0)
    if m.group(3):
        return int(m.group(3))
    return int(m.group(4)) * 1440 + int(m.group(5) or 0) * 60


# 争霸技能 = 通用四技能面板 + 争霸出击说明（2026-11-21 实测：
# `=====争霸技能=====【神威斩】可用【天帝之怒】可用【神恩浩荡】可用【天道裁决】可用 …`）
ZHENGBA_SKILLS = [("a", "神威"), ("q", "天帝"), ("w", "神恩"), ("e", "天道")]


def parse_zhengba_board(blob, now=None):
    """「争霸技能」回复 → ({技能: 已就绪}, 最早可发时间戳或 None)。

    实测：`=====争霸技能=====【神威斩】可用【天帝之怒】可用…`（技能名=通用面板，
    对应 争霸#a/#q/#w/#e）；cd 是墙钟时间（各技能独立冷却 5 分钟），到点即好；
    「可用/可以」= 无冷却。四个技能都没读到就返回 ({}, None)。
    """
    if not blob:
        return {}, None
    now = now if now is not None else time.time()
    tm = time.localtime(now)
    now_sod = tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec
    ready = {}
    nxt = None
    for key, anchor in ZHENGBA_SKILLS:
        i = blob.find(anchor)
        if i < 0:
            continue
        window = blob[i:i + 28]
        m = re.search(r"(?:cd|ed|od|∞)\D{0,3}(\d{1,2})\D(\d{1,2})\D(\d{1,2})", window)
        ok_pos = min([p for p in (window.find("可用"), window.find("可以")) if p >= 0] or [-1])
        if ok_pos >= 0 and (m is None or ok_pos < m.start()):
            ready[key] = True
            continue
        if m:
            sod = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            if sod <= now_sod:
                ready[key] = True
            elif nxt is None or sod < nxt:
                nxt = sod
    nxt_ts = None
    if nxt is not None:
        nxt_ts = now + (nxt - now_sod)
    return ready, nxt_ts


_WEALTH_ALIASES = {
    "金币": ("金币", "国金市", "金市", "金钱"),
    "钻石": ("钻石", "砖石", "钻右", "砖右"),
}


def parse_wealth(blob):
    """「财富」回复 → 金币 / 钻石数量（写 hourly wealth 台账）。

    实测回复（2026-11-26 真实 OCR）：
      ======我的财富====== 国金市:64,262,328 钻石:6,292 轮回石:0/0 副本经验加成0%
    「金币」被 OCR 读成「国金市」这类形近字，所以按别名表匹配；万/亿单位也认。
    读不出返回 {}，原文照样进台账。
    """
    text = ocr.normalize(blob or "").replace(" ", "")
    # 群里常把更早的播报（秘境收益「金币:14,768,011」等）留在可视区，
    # 从「我的财富」往后截，避免把历史金币当成本次余额。
    idx = text.find("我的财富")
    if idx >= 0:
        text = text[idx:]
    out = {}
    for key, aliases in _WEALTH_ALIASES.items():
        for alias in aliases:
            m = re.search(alias + r"[：:]?([\d,]+(?:\.\d+)?)\s*([亿万]?)", text)
            if not m:
                continue
            try:
                num = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            num *= {"万": 10000, "亿": 100000000}.get(m.group(2), 1)
            out[key] = int(num) if num.is_integer() else num
            break
    # 轮回石：「轮回石:额度/数量」（2026-12-06 用户确认，不能套别名表单数正则）。
    # 左边是轮回boss消耗额度，右边才是兑换摘星令消耗的持有数量。
    # 实测 OCR 常在前头粘一个杂字（c轮回石 / q轮回石），re.search 从子串匹配即可。
    m = re.search(r"轮回石[：:]?\s*(\d+)\s*/\s*(\d+)", text)
    if m:
        out["轮回石额度"] = int(m.group(1))
        out["轮回石数量"] = int(m.group(2))
    return out


REPLY_PARSERS = {
    "zhenfa": parse_zhenfa,
    "mats": parse_qiantian,
    "heishi": parse_heishi,
    "role": parse_role,
    "wealth": parse_wealth,
}


# ---- 花钻门禁（spend 任务）：查「属性」→ 钻石超门槛才执行寻宝/摘星扫荡 ----


RE_SKY_ANCHOR = re.compile(r"^[@＠]\S{0,5}$")


def _reply_mentions(cfg):
    """本机账号的 @ 称呼；未配置时保持旧行为，不按归属剔除。"""
    raw = getattr(cfg, "raw", None) or {}
    mission = raw.get("mission", {}) or {}
    values = mission.get("reply_mentions") or ()
    if isinstance(values, str):
        values = (values,)
    return tuple(str(v).strip() for v in values if str(v).strip())


def _anchor_owned(anchor, mentions=None):
    """回复锚点是否属于本机账号；@8 这类 OCR 糊字按旧逻辑保留。"""
    if not mentions:
        return True
    text = ocr.normalize(anchor or "").strip()
    for name in mentions:
        want = ocr.normalize(name)
        if not want.startswith("@"):
            want = "@" + want
        # 2026-12-19（飞龙在天2）：微信号昵称带纯数字后缀（@飞龙在天2），游戏回复
        # 只 @ 角色昵称（@飞龙在天）→ 去掉尾部纯数字再匹配；带中文的仍按原规则。
        cands = [want]
        base = re.sub(r"\d+$", "", want)
        if base != want and len(base) > 2:
            cands.append(base)
        for cand in cands:
            if text == cand:
                return True
            # 实测本机中文称呼后会粘 OCR 噪声（@龙霸天x / @龙霸天9），不能误判别人；
            # 后缀仍带中文才可能是「@龙霸天徒弟」这类完整他人昵称。
            if (text.startswith(cand) and re.search(r"[\u4e00-\u9fff]", cand)
                    and not re.search(r"[\u4e00-\u9fff]", text[len(cand):])):
                return True
    # 明确写出中文姓名的才是其他玩家；@8/@8ky 等无法辨认的不误杀。
    return not re.search(r"[\u4e00-\u9fff]", text)


def _last_sky_block(lines, mentions=None):
    """最后一个 @ 开头短行（游戏回复头）及其后连续的左侧文本；遇到下一行 @ 或右侧气泡截断。

    OCR 常把「@sky」读成「@8」「@8ky」之类，所以只认 @/＠ 开头的短行做锚点，
    不锚定具体字符。玩家气泡靠右（x 大），不会被当成回复头。
    """
    idxs = [i for i, l in enumerate(lines) if RE_SKY_ANCHOR.match(ocr.normalize(l.text.strip()))]
    idxs = [i for i in idxs if _anchor_owned(lines[i].text, mentions)]
    if not idxs:
        return ""
    i = idxs[-1]
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    parts = []
    for l in lines[i:]:
        if l.x > 0.55 * w:
            break
        if parts and "@" in l.text:
            break
        parts.append(l.text)
    return "".join(ocr.normalize(t) for t in parts)


RE_KV = re.compile(r"([\u4e00-\u9fff]{1,6})[：:]([\d,]+)")


def parse_stats(blob):
    """「属性」回复 → 数值字典（去千分位逗号）。"""
    stats = {}
    for k, v in RE_KV.findall(blob):
        try:
            stats[k] = int(v.replace(",", ""))
        except ValueError:
            pass
    return stats


def parse_daily_progress(blob):
    """「状态」/进度回复 → 今日打怪、合欢魔主次数（2026-11-25 台账用）。

    游戏实测回执形如「今日打怪 7/8」；合欢格式未实测，做宽松兼容。读不出
    的字段不写进结果，调用方用本地发送计数兜底，原文进台账可核对。
    """
    text = ocr.normalize(blob or "").replace(" ", "")
    out = {}
    m = re.search(r"今日打怪[：:]?(\d+)\s*/\s*(\d+)", text) or re.search(r"打怪[：:]?(\d+)\s*/\s*(\d+)", text)
    if m:
        out["daguai"], out["daguai_cap"] = int(m.group(1)), int(m.group(2))
    m = (re.search(r"今日合欢[：:]?(\d+)\s*/\s*(\d+)", text)
         or re.search(r"合欢魔主[：:]?(\d+)\s*/\s*(\d+)", text))
    if m:
        out["hehuan"], out["hehuan_cap"] = int(m.group(1)), int(m.group(2))
    return out


def parse_zhaixing_progress(blob):
    """「今日摘星」回复 → 可扫最高层、历史通关、轮回石额度、今日阵亡状态。

    实测原文（2026-11-26 台账）：
      「今日挑战层数:8/50 历史最高通关:第8层 今日可扫最高:第7层
        当前进度:今日挑战已结束(曾阵亡/退出),不可进下一层或从第1层重开
        轮回石额度:0/2」
    2026-11-27 用户要求：发「今日摘星」看今天有没有阵亡、死在哪一层，
    死过（或今日挑战已结束）就不能再进下一层。这里多读三个字段：
      · today_floor  = 今日挑战层数 N/50 → 死在/打到第 N 层
      · died         = 含「曾阵亡/阵亡」→ 今天死过
      · blocked_next = 含「今日挑战已结束/不可进下一层」→ 当日不得再进层
    （退出也会让今日挑战结束并标不可进下一层，同样算 blocked_next。）
    """
    out = {}
    blob = ocr.normalize(blob or "")
    m = re.search(r"今日可扫最高[：:]*第?(\d+)层", blob)
    if m:
        out["sweep_max"] = int(m.group(1))
    m = re.search(r"历史最高通关[：:]*第?(\d+)层", blob)
    if m:
        out["cleared"] = int(m.group(1))
    m = re.search(r"今日挑战层数[：:]*(\d+)\s*/\s*\d+", blob)
    if m:
        out["today_floor"] = int(m.group(1))
    # 今日死过：只认「曾阵亡/阵亡」，不把「退出」当死亡（但退出仍 blocked_next）
    out["died"] = bool(re.search(r"阵亡", blob))
    out["blocked_next"] = bool(re.search(
        r"今日挑战已结束|不可进下一层|不可再进|不可进层|不能进下一层", blob))
    m = re.search(r"轮回石额度[：:](\d+)/(\d+)", blob)
    if m:
        out["quota"], out["quota_max"] = int(m.group(1)), int(m.group(2))
    # 摘星令余额（面板若印）：0 就不必再发「进入#摘星楼#摘星令」白挨一句不足
    # 摘星令余额（面板若印）：0 就不必再发「进入#摘星楼#摘星令」白挨一句不足。
    # 括号两种都收：面板「【摘星令】14」闭括号；背包「［24］摘星令（14）」
    # 是开括号（用户 2026-11-30 实测原文）。
    m = re.search(r"摘星令[【\[\(（】\]\)）]?[：:]?\s*[×xX*]?\s*(\d+)(?:/(\d+))?", blob)
    if m:
        out["token"] = int(m.group(1))
        if m.group(2):
            out["token_max"] = int(m.group(2))
    elif re.search(r"没有摘星令|无摘星令|没有[^，。；\n]*摘星|无[^，。；\n]*摘星", blob):
        # 2026-12-06：空背包回执「背包中没有名称含『摘星』的物品」也算没令（token=0），
        # 不能落回 None——否则第 2 步「令<=0 就兑换/暂停」闸门对这种措辞不触发，
        # 没令没石头时会每 15 分钟空跑一轮。兼容「没有…摘星/无…摘星」的空背包措辞。
        out["token"] = 0
    # 当前进度:第N层(战斗中) —— 玩家已经在某层战斗中（手动/上一轮留下的进度），
    # 此时不应再发「进入」指令，直接发技能继续打（2026-12-04 实测：进场回执
    # 「你正在挑战【Boss名】」不带层数，重复进场会导致 floor 丢失 + 白耗摘星令）。
    m = re.search(r"当前进度[：:]*第?(\d+)层", blob)
    if m:
        out["current_floor"] = int(m.group(1))
    out["in_battle"] = bool(
        re.search(r"当前进度[：:]*第?\d+层[（(]?\s*战斗中", blob))
    return out


RE_XIXING_ROAD = re.compile(r"西行|劫难|\d{1,2}\s*/\s*81")


def _is_xixing_road_reply(blob):
    """「我的西行路」回复判定。旧版用「难/层/妖魔/冷却/结束」这类泛词，VM 上把
    「我的状态…结束双修」当成了西行面板（2026-11-28 实测），这里只认面板特征。
    """
    return bool(RE_XIXING_ROAD.search(blob or ""))


RE_XIXING_NAN = re.compile(r"劫难|当前总进度|金币|证道|冷却中")


def _is_xixing_nan_reply(blob):
    """「闯劫难」回复判定。旧版 accept 恒真，群聊刷屏时会把别人的播报
    （如「你在【通天石阶】俯身搜寻」）当成闯劫难结果记进台账（11-28 VM 实测）。
    """
    return bool(RE_XIXING_NAN.search(blob or ""))


RE_XIXING_SLAY = re.compile(
    r"斩妖魔|妖王|击杀|击败|斩杀|败退|后退|退3层|胜利|失败|冷却")


def _is_xixing_slay_reply(blob):
    """「斩妖魔#x」回复判定（同上，别把群聊播报当战果）。

    2026-11-28 起斩妖魔连发 a/q/w/e，冷却中的技能会回「技能冷却中」，也算
    本次斩妖魔的回复（否则会被当成「无回复」而误判成机器人没反应）。
    """
    return bool(RE_XIXING_SLAY.search(blob or ""))


def _is_xixing_reward_reply(blob):
    """「领取#证道功德」回复判定。

    必须先把西行履历面板排除掉：面板底部本来就印着「抵达并斩杀第81难妖王即可
    证道」，旧 accept 只看「证道」二字 → 把面板当成领奖成功（2026-11-28 23:20
    实测把「已闯劫难层数:81/81…即可证道」记成了 confirmed）。
    """
    if not blob or _is_xixing_road_reply(blob):
        return False
    return bool(re.search(r"证道|功德|领取|已领|奖励|获得", blob))


def parse_xixing_road(blob):
    """「我的西行路」/「闯劫难」回复 → 西行状态（宽松启发式）。

    真实回复格式未实测：识别不出的字段一律不写进结果，由 _run_xixing 按
    时间兜底；只有明确命中的阻断信号（结束/通关/金币不足/冷却/待斩妖魔）
    才停发。避免 OCR 抖动时把正常状态误判成停机。
    """
    if not blob:
        return {}
    text = ocr.normalize(blob)
    out = {}
    # 层数：优先认明确字段「已闯劫难层数:10/81」。真实面板（2026-11-28 实测）
    # 底部还印着一行说明「抵达并斩杀第81难妖王即可证道」，若让「第X难」先匹配，
    # 说明里的 81 会被当成当前层 → layer=81 → 误判通关下午就停手（20:04 踩过）。
    # 所以顺序是：层数/81 → 裸 x/81 → 第X难（后面不能跟「妖王」）。
    m = (re.search(r"劫难层数[：:]?\s*(\d{1,2})\s*/\s*81", text)
         or re.search(r"(\d{1,2})\s*/\s*81", text)
         or re.search(r"第(\d{1,2})难(?!妖王)", text)
         or re.search(r"(?:层数|进度)[：:]?(\d{1,2})", text))
    if m:
        out["layer"] = int(m.group(1))
    out["finished"] = (out.get("layer") == 81 or
                       bool(re.search(r"已通关|已抵达(?:第)?81难|抵达81难|证道成功|已证道", text)))
    out["ended"] = bool(re.search(
        r"(?:活动|本期|西行)(?:已)?结束|(?:活动|本期)未开始|不在活动(?:时间|期间)|已截止", text))
    out["no_coin"] = bool(re.search(r"金币不足|金币不够|金币余额不足", text))
    # 「待斩妖魔：无/暂无」= 已清；明确「须先斩妖魔」或带妖王名 = 待打
    pending = bool(re.search(r"须先斩妖魔|需先斩妖魔|先斩妖魔|镇守妖王|妖王镇守", text))
    if re.search(r"待斩妖魔", text):
        m = re.search(r"待斩妖魔[：:]?([^，,；;。\s]{0,12})", text)
        val = (m.group(1) if m else "")
        # 负向词表含「已通关/通关」：2026-11-28 23:0x 实测面板印「当前妖魔关卡:
        # 已通关」，旧表没有它 → 误判还有妖王没斩，收尾不敢领功德。
        pending = bool(val) and not re.match(
            r"^(无|没有|暂无|已清|已斩|已通关|通关|已证道|已通过|否|none)", val)
    # 真实面板（2026-11-28）用「当前妖魔关卡:无」；有名字才说明卡着要斩
    if re.search(r"当前妖魔关卡", text):
        m = re.search(r"当前妖魔关卡[：:]?([^，,；;。\s]{0,12})", text)
        val = (m.group(1) if m else "")
        # 已通关/通关 也要算「没有待斩妖魔」：2026-11-28 23:0x 实测面板印的是
        # 「当前妖魔关卡:已通关」，旧负向词表没有它 → 判成还有妖王没斩，收尾
        # 任务因此误判「今晚无法证道」而不发 领取#证道功德。
        pending = bool(val) and not re.match(
            r"^(无|没有|暂无|已清|已斩|已通关|通关|已证道|已通过|否|none)", val)
    out["pending_demon"] = pending
    m = re.search(r"剩余可用斗法次数[：:]?\s*(\d+)", text)
    if m:
        out["quota"] = int(m.group(1))
    # 「可闯劫难/冷却已好」优先于倒计时字段：真实面板可能同时印着下次 CD
    ready = bool(re.search(
        r"可(?:立即)?闯|闯劫难可用|可以闯|冷却已好|冷却结束"
        r"|下次闯劫难[：:]?\s*(?:现在|已可|可闯)", text))
    cd = None if ready else re.search(r"(?:倒计时|冷却)[：:]?(\d{1,3})[:：分](\d{1,2})", text)
    if cd:
        out["cooldown_sec"] = int(cd.group(1)) * 60 + int(cd.group(2))
    elif not ready:
        # 真实面板把下次时间印成「下次闯劫难:20:09:48」——是**墙钟时刻**不是剩余
        # 时长（20:04 查、CD 9 分钟 → 20:09:48）。换算成距现在多少秒，超过 1 小时
        # 就当成 OCR 噪声不认，交给 routine 的间隔兜底。
        hms = re.search(r"下次闯劫难[：:]?\s*(\d{1,2})[:：](\d{2})[:：](\d{2})", text)
        if hms:
            out["next_clock"] = "%s:%s:%s" % hms.groups()
            lt = time.localtime()
            target = (int(hms.group(1)) * 3600 + int(hms.group(2)) * 60
                      + int(hms.group(3)))
            now_sod = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
            delta = target - now_sod
            if delta < 0:
                delta += 86400
            if 0 <= delta <= 3600:
                out["cooldown_sec"] = delta
        else:
            sec = re.search(r"冷却[：:]?(\d{1,3})秒", text)
            if sec:
                out["cooldown_sec"] = int(sec.group(1))
            elif re.search(r"冷却中|cd中|尚在冷却", text):
                out["cooldown_sec"] = -1  # 命中冷却但读不出秒数
    return out


# ---- 秘境战斗挡道（用户 2026-11-28 截图：@好运气 ❌ 秘境战斗未结束）----
# 秘境里打着怪时，别的指令（闯劫难/双修/争霸/打怪…）会被游戏直接挡回：
# 「❌ 秘境战斗未结束。发送【秘境#a/q/w/e】出手，或【秘境逃跑】」。
# 这条回复既不是本次指令的结果，也会让 routine 判成「无回复」→ 指令白丢。
# 现在的处理：认出来 → 替它出手把这场打完（只发秘境#a，神威斩无 CD，不抢
# q/w/e 的冷却）→ 原指令重发一次。
RE_MIJING_BUSY = re.compile(r"秘境战斗未结束|秘境战斗(?:正在)?进行中|请先完成秘境")
RE_MIJING_FIGHT = re.compile(
    r"造成|敌方剩余|战斗胜利|倒下了|你击败了|挑战失败|你已阵亡|被传送回|气血")
RE_MIJING_DONE = re.compile(r"战斗胜利|倒下了|你击败了|挑战失败|你已阵亡|被传送回")

# 防递归：清理战斗时发的「秘境#a」本身也走 _query_reply，别又触发一次清理
_MIJING_CLEARING = contextvars.ContextVar("mijing_clearing", default=False)


def _mijing_busy(blob):
    """这条回复是不是「秘境战斗未结束」的挡道提示。"""
    return bool(RE_MIJING_BUSY.search((blob or "").replace(" ", "")))


def _mijing_auto_clear(cfg):
    """mission.auto_clear_mijing（默认 true）：被秘境战斗挡道时是否替它打完。"""
    try:
        sec = (cfg.raw.get("mission") or {})
    except Exception:
        return True
    val = sec.get("auto_clear_mijing", True)
    return bool(val)


def _clear_mijing_battle(cfg, win, scale, hits=5):
    """替卡住的秘境战斗出手，打完这场好让原指令能发出去。

    返回 True = 战斗已有结果（胜利或战败被传送回）；False = 打不动/读不到，
    本轮放弃（不刷屏，交给秘境主循环）。
    """
    if _MIJING_CLEARING.get():
        return False
    token = _MIJING_CLEARING.set(True)
    try:
        for i in range(hits):
            if _stopped():
                return False
            blob = _query_reply(
                cfg, win, scale, "秘境#a",
                # 2026-12-18：回执又是「秘境战斗未结束」时也要认，说明这一击没落地/
                # 战斗还没完，继续打；旧逻辑 accept 不认它 → 直接判打不动放弃。
                accept=lambda b: (bool(RE_MIJING_FIGHT.search((b or "").replace(" ", "")))
                                  or _mijing_busy(b)),
                timeout=12, attempts=1)
            if not blob:
                return False
            if RE_MIJING_DONE.search(blob.replace(" ", "")):
                record_ledger(cfg, "mijing", event="cleared", hits=i + 1,
                              reply=blob[:140])
                return True
        record_ledger(cfg, "mijing", event="clear_failed", hits=hits)
        return False
    finally:
        _MIJING_CLEARING.reset(token)


def _fallback_query_blocks(lines, tail):
    """只读查询的无 @ 锚点兜底切块（2026-11-30）。

    长面板回复（如「我的灵植园」6 块地+页脚）把自己的 @ 锚点顶出可视区时，
    _sky_blocks 切出 0 块，明明回执就在屏幕上却判「读不出」。这里把本次指令
    之后的左侧面板文本（跳过右侧自己发的气泡）按连续段拼成块，交给 accept
    判定。accept 关键词本身足够专有（灵植园等级/已成熟/我的阵营…），别人
    群聊不会误命中。
    """
    blocks = []
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    buf = []
    for ln in tail:
        if ln.x > 0.55 * w:          # 右侧自己发的指令气泡，隔断
            if buf:
                blocks.append("".join(buf))
                buf = []
            continue
        buf.append(ocr.normalize(ln.text))
    if buf:
        blocks.append("".join(buf))
    return blocks


# 2026-12-19：Windows 小窗口里长面板回复（秘境状态 / 角色 / 我的灵植园）比消息区
# 高，微信自动滚到底部 → 顶部「@我/等级/界域」被顶出可视区，OCR 只剩页脚按钮行，
# 状态回复一直「未识别」、角色等级一直「读不出」。读回复超过 CLIPPED_SCROLL_AFTER
# 秒仍没命中 accept，就滚轮往上翻再 OCR 一次（读完滚回底部）。
CLIPPED_SCROLL_AFTER = 2.0
CLIPPED_SCROLL_UP = 4
CLIPPED_SCROLL_DOWN = 8


def scrolled_reply_lines(cfg, win, up=CLIPPED_SCROLL_UP, down=CLIPPED_SCROLL_DOWN):
    """长回复顶部被顶出可视区时的兜底：消息区往上滚几格再截图 OCR，随后滚回底部。

    返回滚上去之后识别到的 lines（滚不动/截图失败返回 []）；归属判断与 accept
    仍由调用方用自己的块切分去做，本函数不判内容。
    """
    if _stopped():
        return []
    point = None
    lines = []
    try:
        img = capture.capture(win)
        scale = capture.pixel_scale(win, img)
        ox, oy, rw, rh = capture.rect_from_region(cfg.region("messages"),
                                                 capture.size_of(img))
        # 滚动点取消息区正中（与 act.switch_chat 翻会话列表的坐标换算一致）
        point = (win.x + (ox + rw * 0.5) / scale, win.y + (oy + rh * 0.5) / scale)
        act.scroll_at(point[0], point[1], up)
        time.sleep(0.5)
        lines = ocr.recognize(capture.crop_ratio(capture.capture(win),
                                                 cfg.region("messages")))
    except Exception:
        lines = []
    finally:
        if point is not None:
            try:
                # 滚回底部（多滚几格，到底自动停），恢复新消息在最下方的默认视图
                act.scroll_at(point[0], point[1], -down)
                time.sleep(0.2)
            except Exception:
                pass
    return lines


def _query_reply(cfg, win, scale, text, accept, timeout=30, changed=True, attempts=2):
    """发一条查询指令，等 @sky 回复块出现且被 accept 命中；超时返回空串。

    changed=False：查询回复可能与上一条完全一致（如重复查「角色」），文本变化
    检测会把它当成"没回复"一直等到超时。此时改成确认发送回执后短等待，直接读
    最后一块并只看 accept；这类查询都是只读的，读到的是同一份数据，无副作用。

    attempts：群里消息刷屏时回复可能被顶出可视区，读不到就重发一次查询
    （只读指令重发无害），每次重发重新抓 pre，避免上一轮迟到的回复干扰判断。

    2026-11-25 摘星连查失败修复：群里所有消息（含打怪/BOSS 伤害播报）都以
    @龙霸天 开头，目标回复（如「属性」面板）常被后续播报挤成非最后一块。
    旧逻辑只看 _last_sky_block（最后一块）→ accept 永远不匹配 → 超时判「无回复」，
    摘星因此连续 4 天卡在属性查询。改为扫描所有「本次新增」的 @ 块逐一跑 accept。
    """
    if _stopped():
        return ""
    mentions = _reply_mentions(cfg)
    # 「发指令+读回复」是一个原子事务：锁住防止其他任务线程在中间插进别的指令，
    # 否则读到的回复可能是别人那条的。RLock 可重入，routine 里的连续查询各自加锁。
    with act.SEND_LOCK:
        last_exc = None
        attempt = 0
        busy_block = ""
        retried = False
        while attempt < attempts:
            attempt += 1
            pre_lines = ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
            pre = _last_sky_block(pre_lines)
            # changed=True：记下发送前已有的全部块，之后只认「不在其中」的新块，
            # 避免上一轮迟到的回复/旧面板被当成这次查询结果。
            pre_blocks = _sky_blocks(pre_lines, mentions=mentions) if changed else []
            for _ in range(2):
                try:
                    _guard_chat(cfg, win)
                    typed = act.type_into_composer(cfg, win, scale, text)
                    act.confirm_sent(cfg, win, scale, text,
                                     pasted=bool((typed or {}).get("verified")))
                    break
                except act.ActError as exc:
                    # 校验失败=没发出去，重试一次（微信输入框偶发失焦）
                    last_exc = exc
                    time.sleep(0.6)
            else:
                raise last_exc
            if not changed:
                time.sleep(1.0)
            sent_at = time.time()
            deadline = time.time() + timeout
            scrolled = False       # 本次发送是否已做过「往上滚看长回复」兜底
            while time.time() < deadline:
                if _stopped():
                    return ""
                time.sleep(0.7)
                lines = ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
                if changed:
                    # 扫描所有新增块（刷屏时目标回复不一定是最后一块）。
                    # _sky_blocks 定义在后面，运行时解析，这里可安全调用。
                    candidates = [b for b in _sky_blocks(lines, mentions=mentions)
                                  if b and b not in pre_blocks]
                else:
                    # changed=False（我的阵营/六界应援/争霸技能/六界榜单这类只读
                    # 查询）：旧逻辑只读「最后一块」，且发完只等 1 秒。群里一刷屏
                    # （秘境/打怪播报），面板回复就被顶到中间 → 永远读成空串，
                    # 于是「争霸技能回复读不出」每轮跳过，争霸一条都不发
                    # （2026-11-28 两台 VM 实测）。
                    # 改为：轮询到 timeout，只认「自己这条指令之后」出现的块，
                    # 既不会被别人后来的播报挤掉，也不会把上一条旧面板当结果。
                    cut = _own_cmd_index(lines, text)
                    tail = lines[cut + 1:] if cut is not None else lines
                    candidates = (_sky_blocks(tail, mentions=mentions) if cut is not None
                                  else [_last_sky_block(lines, mentions=mentions)])
                    # 2026-12-15 修复（排位任务连续多天「读不出战力/无回复」根因）：
                    # 刷屏时面板被夹在播报中间，_sky_blocks/_last_sky_block 切出的块
                    # 都是播报（非空但不命中 accept），旧逻辑因 candidates 非空而不触发
                    # 兜底 → 超时判「无回复」。现改为：本轮候选块只要没有一块命中
                    # accept，就追加 _fallback_query_blocks 扫描更广范围一起判。accept
                    # 关键词足够专有（等级/战力/排位…），误命中别人群聊的概率极低；
                    # candidates 全空时同样追加（与原行为一致，不回归）。
                    if not any(b and accept(b) for b in candidates):
                        candidates = candidates + _fallback_query_blocks(lines, tail)
                for block in candidates:
                    if block and accept(block):
                        _note_group_reply(cfg)
                        return block
                    if block and _mijing_busy(block):
                        busy_block = block
                if not scrolled and time.time() - sent_at >= CLIPPED_SCROLL_AFTER:
                    # 回复还没命中 accept，可能长面板顶部被滚出可视区：滚上去再判一次
                    scrolled = True
                    up_lines = scrolled_reply_lines(cfg, win)
                    up_blocks = _sky_blocks(up_lines, mentions=mentions) if up_lines else []
                    if not any(b and accept(b) for b in up_blocks):
                        up_blocks = up_blocks + _fallback_query_blocks(up_lines, up_lines)
                    for block in up_blocks:
                        if block and accept(block):
                            _note_group_reply(cfg)
                            return block
                        if block and _mijing_busy(block):
                            busy_block = block
            # 被「秘境战斗未结束」挡回：替它把这场打完，再把原指令重发一次。
            # 只重发一次（retried），避免秘境一直打不完时死循环刷屏。
            if busy_block and not retried and _mijing_auto_clear(cfg):
                busy_block = ""
                retried = True
                if _clear_mijing_battle(cfg, win, scale):
                    attempts += 1     # 给原指令一次重发机会
                    time.sleep(1.0)
        # 到这里就是「发了但一条合格回复都没有」：检查当前群沉默了多久，
        # 满 180 秒（所有任务共享计时）就换下一个群。换群不重发本条指令，
        # 避免把消耗金币/次数的指令在另一个群再打一遍。
        _note_group_silent(cfg, win, scale, what=text)
        return ""


def _spend_treasure(cfg, win, scale, count):
    blob = _query_reply(
        cfg, win, scale, "寻宝boss#%d" % count,
        accept=lambda b: any(k in b for k in ("寻宝", "召唤", "boss")),
    )
    if not blob:
        return {"status": "failed", "why": "寻宝召唤无回复", "command": "寻宝boss#%d" % count}
    killed_in = None
    for i in range(12):
        skill = "寻宝#%s" % ("a" if i % 2 == 0 else "q")
        reply = _query_reply(cfg, win, scale, skill, accept=lambda b: True, timeout=20)
        if any(k in reply for k in ("结算", "击杀", "奖励", "掉落", "寻宝结束")):
            killed_in = i + 1
            break
    out = {"status": "sent", "command": "寻宝boss#%d" % count, "killed_in": killed_in}
    if killed_in is None:
        out["why"] = "12 次技能未确认击杀，可能还在打，请留意群里"
    return out


def _tower_takes_quota(cfg):
    """爬塔任务启用时，00:00 的自动扫荡让路（两者抢同一份轮回石额度）。

    用户 2026-11-26 要的是逐层爬塔；扫荡须「今日未手动挑战」且同样按 10 点/层
    扣额度，先扫荡完爬塔就没额度了。想恢复每日扫荡把 zhaixing_tower 的
    priority_over_sweep 设成 false（或直接停用爬塔任务）。
    """
    sec = cfg.raw.get("zhaixing_tower") or {}
    if sec.get("priority_over_sweep") is False:
        return False
    for t in cfg.tasks:
        if t.get("routine") == "zhaixing_tower":
            return t.get("enabled", True) is not False
    return False


def _spend_zhaixing(cfg, win, scale, stats, yao):
    if _tower_takes_quota(cfg):
        return {"status": "skipped",
                "why": "已启用摘星楼爬塔（共用轮回石额度），今日不扫荡"}
    if yao:
        stats["流派"] = "妖族"
    safe = zhaixing.max_safe_layer(stats)
    if safe < 1:
        return {"status": "skipped", "why": "闪避/生存不满足第 1 层斩杀线", "safe_layer": 0}
    prog_blob = _query_reply(cfg, win, scale, "今日摘星", accept=lambda b: "可扫最高" in b)
    prog = parse_zhaixing_progress(prog_blob)
    sweep_max = prog.get("sweep_max", 0)
    if sweep_max < 1:
        return {"status": "skipped", "why": "今日可扫最高读不出（可能今日已扫或未通关）", "safe_layer": safe}
    n = min(safe, sweep_max)
    quota = prog.get("quota", 0)
    if quota < n * 10:
        return {
            "status": "skipped",
            "why": "轮回石额度 %d 不够扫 %d 层（需 %d）" % (quota, n, n * 10),
            "safe_layer": safe, "sweep_max": sweep_max,
        }
    blob = _query_reply(cfg, win, scale, "扫荡摘星#%d" % n, accept=lambda b: any(k in b for k in ("扫荡", "摘星")))
    if not blob:
        # 请求回复读不到就不发确认（防误确认），时点内后续 tick 也不会重扫
        return {
            "status": "sent-unconfirmed",
            "command": "扫荡摘星#%d" % n,
            "safe_layer": safe, "sweep_max": sweep_max, "confirmed": False,
        }
    # 文档（2026-11-20 指令查询）：消耗轮回石额度，需【确认扫荡】才执行
    done = _query_reply(cfg, win, scale, "确认扫荡",
                        accept=lambda b: any(k in b for k in ("扫荡", "完成", "获得", "奖励", "钻石")),
                        timeout=25)
    return {
        "status": "sent",
        "command": "扫荡摘星#%d" % n,
        "safe_layer": safe, "sweep_max": sweep_max, "confirmed": bool(done),
        "confirm_reply": (done or "")[:80],
    }


# ---- 摘星楼爬塔（用户 2026-11-26 贴的官方指令原文）----
# 原文要点：
#   · 进入#摘星楼 / 进入#摘星楼#摘星令；每日仅一轮，0 点重置；共 50 层
#   · 每层耗轮回石额度 10 点或 1 枚摘星令
#   · 阵亡后可回血打完本层领奖，但不可进下一层／不可从第 1 层重开；退出同样结束今日
#   · 当天用摘星令进入后，自己打 16 层及以后无钻石（改随机三级宝石）→ 停在 15 层
#   · 扫荡摘星须今日未手动挑战，可扫层数=历史最高-1（见 _spend_zhaixing）
#   · 摘星技能与秘境/世界boss 共用冷却；摘星进行中世界boss 不发、秘境不发技能
ZHAIXING_FLAG_FILE = "zhaixing_active.json"

ZX_TOWER_DIED = ("阵亡", "死亡", "战败", "被击败", "气血耗尽", "已倒下")
ZX_TOWER_CLEAR = ("通关", "击败", "战胜", "通过本层", "进入下一层", "下一层", "已通过")


def _zhaixing_flag_path(cfg):
    return os.path.join(cfg.state_dir, ZHAIXING_FLAG_FILE)


def zhaixing_active(cfg, now=None):
    """摘星楼是否正在进行：返回 flag dict（含 until/floor），没在爬返回 None。

    世界boss（调度线程）和秘境（mission 线程）都读这个文件决定让路。flag 自带
    until，调度线程意外退出时最多 active_ttl_sec 后自动失效，不会永久压住世界boss。
    """
    now = now if now is not None else time.time()
    try:
        with open(_zhaixing_flag_path(cfg), "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except (OSError, ValueError, TypeError):
        return None
    if not data.get("active"):
        return None
    if float(data.get("until") or 0) <= now:
        return None
    return data


def set_zhaixing_active(cfg, on, ttl=None, **extra):
    """写/清「摘星进行中」标记；原子替换失败时降级直写（沙箱/占用场景）。"""
    path = _zhaixing_flag_path(cfg)
    os.makedirs(cfg.state_dir, exist_ok=True)
    now = time.time()
    payload = {"active": bool(on), "ts": now,
               "until": now + float(ttl or 1800) if on else 0}
    payload.update(extra)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
    return payload


def _worldboss_zhaixing_skip(cfg):
    """摘星任务从首次查询到整轮结束都暂停世界boss；结束后下一轮自动恢复。"""
    running = _zhaixing_task_running.is_set()
    zx = zhaixing_active(cfg)
    if not running and not zx:
        return None
    floor = (zx or {}).get("floor")
    why = "摘星任务进行中（第 %s 层），世界boss 暂停，摘星完成后恢复" % (floor or "?")
    record(cfg, "worldboss_paused_zhaixing", floor=floor, why=why)
    return {"status": "skipped", "why": why}


def parse_zhaixing_tower(blob):
    """「进入#摘星楼」/「摘星#X」回复 → {floor, died, cleared, need_enter,
    no_quota, token_short, ended}。

    回复原文还没实测样本，只做宽松识别：层数取「第N层」，阵亡/通关取关键词，
    额度不足取「轮回石额度不足/摘星令不足」，读不出就全部留空，由调用方保守停手
    （宁可停一天，也不盲目连发消耗轮回石）。

    token_short 单独标出「摘星令」这一类不足（用户 2026-11-26 实测回执
    「❌ 摘星令不足」就是进不去）：这类不消耗轮回石，调用方可以当场改发
    「进入#摘星楼」用轮回石进，别把一整天判死。
    """
    out = {"floor": None, "died": False, "cleared": False, "need_enter": False,
           "no_quota": False, "token_short": False, "ended": False}
    if not blob:
        return out
    text = ocr.normalize(blob)
    m = re.search(r"第(\d{1,2})层", text)
    if m:
        out["floor"] = int(m.group(1))
    # 2026-11-30 00:14 真实回执：进场成功是「摘星楼•1层|•枉死山魈【进入战斗】…
    # 发送【摘星#技能】开战」——层数格式是「摘星楼•N层」不带「第」字。
    # 2026-12-09 实测再补两种 OCR 形态：「摘星楼.2层」（• 被识成句点）和
    # 「摘星楼6层」（无分隔符），此前都解析不到 floor，导致本地层数卡在旧值、
    # 真实已爬到更高层却没同步，属性斩杀线/停层判断全错。分隔符做成可选并兼容 .
    if out["floor"] is None:
        m2 = re.search(r"摘星楼[•·・.]?\s*(\d{1,2})\s*层", text)
        if m2:
            out["floor"] = int(m2.group(1))
    out["died"] = any(k in text for k in ZX_TOWER_DIED)
    out["cleared"] = any(k in text for k in ZX_TOWER_CLEAR)
    # 2026-11-27 实测回执（用户截图，@好运气 群）：
    #   「❌上一层已通关，请先发送【进入#摘星楼】挑战第5层（每层须先进入再发送
    #     【摘星#技能】）」
    # 含义是「当前层已过，但要进下一层必须先手动发进入指令」，这里含「通关」
    # 会被 cleared 命中，但「第5层」是**目标层**不是已通关层，绝不能 +1。
    # 单独标 need_enter，调用方据此把 floor 记成目标层 N 并立刻重发进入指令。
    out["need_enter"] = bool(re.search(
        r"上一层已通关|须先进入|请先.{0,12}进入.{0,12}摘星楼|每层须先进入", text))
    out["token_short"] = bool(re.search(
        r"摘星令(?:数量|额度|余额)?(?:不足|不够|已?用完|已用尽)"
        r"|没有摘星令|无摘星令", text))
    out["no_quota"] = out["token_short"] or bool(re.search(
        r"轮回石(?:额度)?不足|额度不足|轮回石不足|额度已用(?:完|尽)", text))
    # 2026-11-30 真实回执校准：「今日已挑战:1/50层」是**进度**（当前爬到第 1 层），
    # 不是「已结束」——此前 ended 正则命中「今日已」把进场成功误判成当天弃疗
    # （00:14 进了第 1 层后技能一发没发，白耗 1 个摘星令）。在场特征（【进入战斗】
    # /开战提示/防守方血量）或进度数字存在时不判 ended。
    battle_live = bool(re.search(
        r"【进入战斗】|摘星#?技能】?\s*开战|防守方[\d,]+\s*/", text))
    progress = bool(re.search(r"今日已挑战[:：]\s*\d+\s*/\s*\d+", text))
    ended_hit = bool(re.search(
        r"已结束|不可再进|明日再来|无法(?:进入|再进)|今日(?:已|挑战已|仅)", text))
    out["ended"] = ended_hit and not battle_live and not progress
    return out


# ---- 摘星楼斩杀线（用户 2026-11-28 表格）----
# 每层摘星怪属性：(攻击下限, 攻击上限, 法防/物防, 暴击, 防爆/命中, 生命)
# ①命中斩杀线：自身闪避÷3 ≥ 摘星命中 → 100% 闪避（妖族 ÷2.7）
# ②攻击斩杀线：自身生命÷5 + 自身最低防御×2 ≥ 摘星攻击上限 → 100% 不死
#   （前提：自身防爆 ≥ 摘星暴击）
ZHAIXING_FLOOR_REQ = [
    (2800, 8400, 1200, 1800, 2400, 120000),
    (5600, 16800, 2400, 3600, 4800, 240000),
    (8400, 25200, 3600, 5400, 7200, 360000),
    (11200, 33600, 4800, 7200, 9600, 480000),
    (14000, 42000, 6000, 9000, 12000, 600000),
    (16800, 50400, 7200, 10800, 14400, 720000),
    (19600, 58800, 8400, 12600, 16800, 840000),
    (22400, 67200, 9600, 14400, 19200, 960000),
    (25200, 75600, 10800, 16200, 21600, 1080000),
    (28000, 84000, 12000, 18000, 24000, 1200000),
    (36400, 109200, 15600, 23400, 31200, 1560000),
    (44800, 134400, 19200, 28800, 38400, 1920000),
    (53200, 159600, 22800, 34200, 45600, 2280000),
    (61600, 184800, 26400, 39600, 52800, 2640000),
    (70000, 210000, 30000, 45000, 60000, 3000000),
    (78400, 235200, 33600, 50400, 67200, 3360000),
    (86800, 260400, 37200, 55800, 74400, 3720000),
    (95200, 285600, 40800, 61200, 81600, 4080000),
    (103600, 310800, 44400, 66600, 88800, 4440000),
    (112000, 336000, 48000, 72000, 96000, 4800000),
    (126000, 378000, 54000, 81000, 108000, 5400000),
    (140000, 420000, 60000, 90000, 120000, 6000000),
    (154000, 462000, 66000, 99000, 132000, 6600000),
    (168000, 504000, 72000, 108000, 144000, 7200000),
    (182000, 546000, 78000, 117000, 156000, 7800000),
    (196000, 588000, 84000, 126000, 168000, 8400000),
    (210000, 630000, 90000, 135000, 180000, 9000000),
    (224000, 672000, 96000, 144000, 192000, 9600000),
    (238000, 714000, 102000, 153000, 204000, 10200000),
    (252000, 756000, 108000, 162000, 216000, 10800000),
    (280000, 840000, 120000, 180000, 240000, 12000000),
    (308000, 924000, 132000, 198000, 264000, 13200000),
    (336000, 1008000, 144000, 216000, 288000, 14400000),
    (364000, 1092000, 156000, 234000, 312000, 15600000),
    (392000, 1176000, 168000, 252000, 336000, 16800000),
    (420000, 1260000, 180000, 270000, 360000, 18000000),
    (448000, 1344000, 192000, 288000, 384000, 19200000),
    (476000, 1428000, 204000, 306000, 408000, 20400000),
    (504000, 1512000, 216000, 324000, 432000, 21600000),
    (532000, 1596000, 228000, 342000, 456000, 22800000),
    (616000, 1848000, 264000, 396000, 528000, 26400000),
    (700000, 2100000, 300000, 450000, 600000, 30000000),
    (784000, 2352000, 336000, 504000, 672000, 33600000),
    (868000, 2604000, 372000, 558000, 744000, 37200000),
    (952000, 2856000, 408000, 612000, 816000, 40800000),
    (1036000, 3108000, 444000, 666000, 888000, 44400000),
    (1120000, 3360000, 480000, 720000, 960000, 48000000),
    (1204000, 3612000, 516000, 774000, 1032000, 51600000),
    (1288000, 3864000, 552000, 828000, 1104000, 55200000),
    (1372000, 4116000, 588000, 882000, 1176000, 58800000),
]
ZHAIXING_MAX_FLOOR = len(ZHAIXING_FLOOR_REQ)


def parse_attributes(blob):
    """「属性」回复 → {level, hp, dodge, hit, crit, crit_guard, def_min, faction}。

    实测格式（2026-11-28）：emoji 图标 + 「闪　避：44890」「生命：164550/164550」
    「流派：神族」。OCR 去空白后按标签取数；读不出的字段留 None。
    """
    s = ocr.normalize(blob or "")
    if not s or ("属性" not in s and "等级" not in s):
        return {}

    def num(label):
        m = re.search(label + r"[^0-9]{0,4}([\d,，]{2,12})", s)
        if not m:
            return None
        return int(re.sub(r"[,，]", "", m.group(1)))

    attrs = {}
    for key, label in (("level", "等级"), ("dodge", "闪避"), ("hit", "命中"),
                       ("crit", "暴击"), ("crit_guard", "防爆"),
                       ("def_phys", "物防"), ("def_magic", "法防"),
                       ("power", "战力")):
        attrs[key] = num(label)
    m = re.search(r"生命[^0-9]{0,4}([\d,，]{2,12})", s)
    attrs["hp"] = int(re.sub(r"[,，]", "", m.group(1))) if m else None
    m = re.search(r"流派[:：]?([\u4e00-\u9fff]{1,4}?)(?:族|$)", s)
    attrs["faction"] = (m.group(1) + "族") if m else None
    if attrs["def_phys"] is not None and attrs["def_magic"] is not None:
        attrs["def_min"] = min(attrs["def_phys"], attrs["def_magic"])
    else:
        attrs["def_min"] = attrs["def_phys"] or attrs["def_magic"]
    return attrs


def zhaixing_safe_floor(attrs):
    """按斩杀线表算当前属性最高能安全打到的层数；属性读不出返回 None。

    每层满足①（100% 闪避）或②（100% 不死，需防爆≥暴击）即可存活；
    表格逐层递增，遇到第一层两条都不满足就停，返回上一层。
    """
    if not attrs:
        return None
    dodge, hp = attrs.get("dodge"), attrs.get("hp")
    def_min, guard = attrs.get("def_min"), attrs.get("crit_guard")
    if dodge is None and (hp is None or def_min is None or guard is None):
        return None
    div = 2.7 if (attrs.get("faction") or "").startswith("妖") else 3.0
    safe = 0
    for floor, (_, atk_max, _, crit, hit, _) in enumerate(ZHAIXING_FLOOR_REQ, 1):
        dodge_ok = dodge is not None and dodge / div >= hit
        survive_ok = (hp is not None and def_min is not None and guard is not None
                      and hp / 5 + def_min * 2 >= atk_max and guard >= crit)
        if not (dodge_ok or survive_ok):
            break
        safe = floor
    return safe or None


def _record_switch(cfg, task, target, ok, why=None, shot=None, title=None):
    """记录自动切群结果；记录本身失败绝不能影响「发不发」这个安全判定。"""
    payload = {"task": task, "target": target, "ok": ok}
    if why:
        payload["why"] = why
    if shot:
        payload["shot"] = shot
    if title:
        payload["title"] = title
    try:
        record(cfg, "auto_switch", **payload)
    except Exception:
        pass


def _task_group(cfg, task):
    """任务级目标群 → (校验用 needles, 切群用的列表关键词)。

    config 写法两种都认::

        group: 百级群                        # 校验和切群都用这一条
        group: {name: 百级群, match: 百级群}  # 分开写：name 给左侧列表匹配，match 给标题区校验

    2026-11-28 用户：乱斗报名和乱斗任务必须在「部落常驻🏠 ☯️百级群 🈲黄赌毒」
    里做，不在就切过去。emoji 让 OCR 认不稳，所以校验只用「百级群」这种稳定子串，
    切群也是点左侧列表里含「百级群」的那一行（act.switch_chat 要求唯一包含）。
    """
    spec = (task or {}).get("group") if isinstance(task, dict) else None
    if not spec:
        return [], ""
    if isinstance(spec, str):
        spec = {"name": spec, "match": spec}
    if not isinstance(spec, dict):
        return [], ""
    name = str(spec.get("name") or "").strip()
    match = str(spec.get("match") or name).strip()
    return ([match] if match else []), name


# 自动切群失败退避（2026-12-17 日志复盘）：默认群名改过/退群/被筛掉时，左侧会话
# 列表里永远找不到，旧逻辑就让每个任务每次发送前都重切一遍（飞龙在天2 一天刷了
# 700+ 条 auto_switch 失败、反复滚动列表，任务一条也没发出去）。这里两点：
#   ①默认群切不过去时退而试白名单里的其他群，能切过去就先在那个群里跑；
#   ②所有候选都切不过去就冷却一段时间，冷却期内直接按原判定拒绝，不再反复 OCR。
_SWITCH_BACKOFF = {"target": "", "until": 0.0}
SWITCH_BACKOFF_SEC = 600
# 单个群「列表+搜索都找不到」的冷却：同一个群 10 分钟内不重复滚列表，
# 否则一轮兜底要在几个不存在的群上各滚 8 屏再各搜一次，任务全被拖住。
_SWITCH_DEAD = {}

# 微信退出登录/停在登录窗口（2026-12-19 飞龙在天2、好运气两台 Windows 全天被拒）：
# 登录窗标题也叫「微信」，find_window 会一直把它当主窗口返回，标题区校验必然对不上。
# 旧逻辑把它当「不在目标群」去自动切群/自愈，日志写成「找不到群」并刷几百条/天。
# 现在识别到登录界面就记一条 wechat_logged_out（10 分钟限频），并把调度循环整体
# 挂起 LOGGED_OUT_RETRY_SEC 秒后再探测；恢复登录后下一 tick 自动接着跑。
_LOGGED_OUT = {"until": 0.0, "last_log": 0.0}
LOGGED_OUT_RETRY_SEC = 60
LOGGED_OUT_LOG_EVERY_SEC = 600


def _note_logged_out(cfg, task, why):
    """识别到微信登录窗口：挂起调度 + 限频记一条告警。返回 why 方便直接抛出。"""
    now = time.time()
    _LOGGED_OUT["until"] = now + LOGGED_OUT_RETRY_SEC
    if now - float(_LOGGED_OUT.get("last_log") or 0) >= LOGGED_OUT_LOG_EVERY_SEC:
        _LOGGED_OUT["last_log"] = now
        name = task.get("name") if isinstance(task, dict) else task
        record(cfg, "wechat_logged_out", task=name, why=why)
    return why


def _logged_out_waiting(now=None):
    now = time.time() if now is None else now
    return now < float(_LOGGED_OUT.get("until") or 0)


# 切群后标题栏刷新有延迟（2026-12-19 日志复盘：飞龙在天2 12:52~13:48 连续 6 次切到
# 2群 后立刻校验仍读到 1群，13:53 再读已经变成 2群；好运气切到部落常驻后一次读到
# 「x口」）。点击返回成功不等于界面已刷新，给几次机会再判失败，避免误记切群失败。
SWITCH_VERIFY_TRIES = 3
SWITCH_VERIFY_DELAY = 0.6


def _verify_after_switch(cfg, win, extra=None, tries=None, delay=None):
    """切群后重新截图校验标题区，容忍界面刷新延迟；仍失败抛最后一次 GuardError。"""
    extra = extra or {}
    tries = SWITCH_VERIFY_TRIES if tries is None else max(1, int(tries))
    delay = SWITCH_VERIFY_DELAY if delay is None else float(delay)
    last = None
    for idx in range(tries):
        img = capture.capture(win)
        try:
            return safety.verify_target(cfg, capture.title_crops(img, cfg), **extra), img
        except safety.GuardError as exc:
            last = exc
            if idx + 1 < tries:
                time.sleep(delay)
    raise last


def _ensure_chat(cfg, win, task=None, img=None):
    """群校验 + 自动切群：不在目标群时切到默认群，切完必须重新校验通过。

    任务配了 ``group`` 时目标就是那个群（乱斗 → 百级群），否则按 target 白名单
    与默认群。返回 (verify_info, img)。切不过去就把最后一次的 GuardError 抛给
    调用方，保持原来「refused」的语义——宁可什么都不发，也不能发错群。
    """
    needles, switch_name = _task_group(cfg, _task_group_ctx.get())
    extra = {"needles": needles} if needles else {}
    img = img if img is not None else capture.capture(win)
    try:
        info = safety.verify_target(cfg, capture.title_crops(img, cfg), **extra)
        matched = info.get("matched") or ""
        # 换了群（自动切/用户手动点）或首次识别到群 → 沉默计时从这一刻重新开始，
        # 别把上一个群的沉默时长记到新群头上（2026-12-04）。
        if matched and matched != _GROUP_STATE.get("name"):
            _GROUP_STATE["silent_since"] = time.time()
        _GROUP_STATE["name"] = matched or _GROUP_STATE.get("name") or ""
        return info, img
    except safety.GuardError as exc:
        # except 块结束后 exc 会被删除，必须另存一份给下面的兜底 raise 用
        first = exc
    # 先分辨是不是微信退出登录：登录窗标题区必然对不上，这绝不是「切错群」，
    # 不能走自动切群（会被记成「群不存在」还触发 600 秒冷却）
    try:
        login_hit = safety.looks_logged_out(img)
    except Exception:
        login_hit = ""
    if login_hit:
        why = _note_logged_out(
            cfg, task,
            "微信已退出登录：窗口停在登录界面（识别到 %r），暂缓发送等待重新登录" % login_hit)
        raise safety.WeChatLoggedOut(why)
    try:
        if not safety.auto_switch_enabled(cfg):
            raise first
        # 任务级群优先：切群目标就是那个群（不再退回「默认群」，否则乱斗会
        # 被切到 4~15本群，随后校验失败，任务直接拒发）。
        target = switch_name or (needles[0] if needles else "") or safety.default_target(cfg)
        if not target:
            raise first
        now = time.time()
        if _SWITCH_BACKOFF.get("target") == target and now < float(_SWITCH_BACKOFF.get("until") or 0):
            # 上次把候选都试遍了也切不过去：冷却期内不再逐条重试，直接拒发
            raise first
        # 任务级群（乱斗百级群等）不许拿别的群兜底；默认群才可以退到白名单其他群
        candidates = [target]
        if not switch_name:
            try:
                # 2026-12-19 日志复盘：兜底候选必须来自「当前生效白名单」。
                # 网页控制台 target_override 收窄白名单后（好运气 3 个群、飞龙在天2 4 个群），
                # 旧代码用 config 全部 title_contains 兜底，切到 部落4~15本①群/详阅公告
                # 必然校验不过，还把 _SWITCH_BACKOFF 拉满 600 秒，导致整段时间任务全拒发。
                for cand in safety.target_needles(cfg):
                    cand = str(cand or "").strip()
                    if cand and cand not in candidates:
                        candidates.append(cand)
            except Exception:
                # 白名单读不出就只试默认群，别让兜底逻辑把正常切群也带崩
                pass
            candidates = candidates[:4]
        candidates = [c for c in candidates
                      if now - float(_SWITCH_DEAD.get(c) or 0) >= SWITCH_BACKOFF_SEC] or [target]
        last_exc = None
        for cand in candidates:
            try:
                act.switch_chat(cfg, win, cand)
            except Exception as exc:  # ActError / 窗口丢失都算切换失败，不影响原判定
                last_exc = exc
                _SWITCH_DEAD[cand] = time.time()
                # 默认群失败必记（这是用户要改配置的信号）；兜底候选失败先忍着，
                # 全部失败时下面汇总成一条，避免一次发送刷 4 条一样的日志
                if cand == target:
                    _record_switch(cfg, task, cand, False, why=str(exc))
                continue
            try:
                info, img2 = _verify_after_switch(cfg, win, extra)
            except safety.GuardError as second:
                last_exc = second
                path = snapshot(cfg, win, "wrong-chat-switch")
                _record_switch(cfg, task, cand, False, why=str(second), shot=path)
                continue
            _record_switch(cfg, task, cand, True, title=info.get("title_text"))
            _SWITCH_DEAD.pop(cand, None)
            _SWITCH_BACKOFF.update(target="", until=0.0)
            _GROUP_STATE["name"] = info.get("matched") or cand
            _GROUP_STATE["silent_since"] = time.time()
            return info, img2
        _SWITCH_BACKOFF.update(target=target, until=time.time() + SWITCH_BACKOFF_SEC)
        _record_switch(cfg, task, target, False,
                       why="%s；候选 %s 都切不过去，%d 秒内不再尝试切群"
                           % (last_exc or "切群失败", "/".join(candidates), SWITCH_BACKOFF_SEC))
        raise first
    except safety.GuardError:
        raise
    except Exception:
        # 配置读不出/切群链路里任何意外：按原判定拒绝发送，绝不降级放行
        raise first


def _guard_chat(cfg, win, task=None):
    """routine 中途用户可能切走会话，每次发送前重验标题区，防指令发错群。"""
    try:
        _ensure_chat(cfg, win, task)
    except safety.GuardError as exc:
        raise act.ActError("会话校验失败：%s" % exc)


# ---- 群连续 3 分钟无回复就换下一个群（2026-12-04 用户确认的方案）----
# 群里的机器人被踢 / 被禁言 / 群消息被限流时，指令发得出去但永远等不到回复，
# 任务就整晚空转。这里按「当前群连续多久没有合格回复」计时：所有任务共享同一份
# 沉默起点，任意一条符合 accept 的回复立即重置；满 silent_switch_after_sec
# （默认 180 秒）就切到白名单里的下一个群，切完必须重新校验标题区才算成功。
# 计时只在内存，进程重启后从首次识别当前群重新计，不落盘。
_GROUP_STATE = {"name": "", "silent_since": 0.0, "last_switch_at": 0.0,
                "last_to": ""}


def _target_cfg(cfg):
    raw = getattr(cfg, "target", None)
    return raw if hasattr(raw, "get") else {}


def group_silent_sec(cfg):
    """当前群连续多少秒没有合格回复才换群（target.silent_switch_after_sec，默认 180）。"""
    raw = _target_cfg(cfg).get("silent_switch_after_sec")
    try:
        n = 180 if raw is None else int(raw)
    except (TypeError, ValueError):
        n = 180
    return max(1, n)


def next_group(cfg, current=""):
    """白名单里 current 的下一个群（循环）；current 认不出来就用第一个。"""
    # 只在当前生效白名单里轮换（target_override 收窄后不能切到 config 里的旧群）
    names = [n for n in safety.target_needles(cfg) if n]
    if not names:
        return ""
    if current in names:
        return names[(names.index(current) + 1) % len(names)]
    return names[0]


def _note_group_reply(cfg=None):
    """读到任何一条合格回复 → 这个群还活着，沉默计时从现在重新开始。"""
    _GROUP_STATE["silent_since"] = time.time()


def _note_group_silent(cfg, win=None, scale=None, what=""):
    """一次查询没拿到合格回复：沉默满 180 秒就换下一个群，换成功后重新计时。

    换群只是兜底优化，任何异常（配置/窗口/OCR 出问题）都不许往上冒——
    它挂在 `_query_reply` 的出口上，抛出去就等于整条发送链路崩了。
    """
    try:
        # 任务自己锁了群的（乱斗必须百级群）不许乱换：换走也会被下次校验拽回来
        if _task_group_ctx.get():
            return False
        # 世界boss 同理：必须待在召唤群，轮次内不被沉默计时切走
        if _worldboss_round_ctx.get():
            return False
        if not safety.auto_switch_enabled(cfg):
            return False
        now = time.time()
        since = float(_GROUP_STATE.get("silent_since") or 0)
        if since <= 0:
            # 还没识别过群：先开始计时，不立刻切
            _GROUP_STATE["silent_since"] = now
            return False
        silent_sec = now - since
        if silent_sec < group_silent_sec(cfg):
            return False
        cur = _GROUP_STATE.get("name") or ""
        target = next_group(cfg, cur)
        if not target or target == cur:
            return False
        _GROUP_STATE["last_switch_at"] = now
        silent = int(silent_sec)
        try:
            if win is None:  # 秘境等没有现成窗口的调用方，切换前才取，避免每轮空截图
                win, _img, scale = prepare(cfg, None)
            act.switch_chat(cfg, win, target)
            info, _img = _verify_after_switch(cfg, win, {"needles": [target]})
        except Exception as exc:  # 切群任何异常都不能把发送链路带崩，只记账
            record(cfg, "group_switch", frm=cur, to=target, ok=False, why=str(exc)[:200])
            record_ledger(cfg, "group", event="switch_failed", frm=cur, to=target,
                          silent_sec=silent, what=what, why=str(exc)[:200])
            return False
        _GROUP_STATE.update(name=info.get("matched") or target,
                            silent_since=time.time(), last_to=target)
        record(cfg, "group_switch", frm=cur, to=target, ok=True,
               why="%d 秒无回复" % silent, title=info.get("title_text"))
        record_ledger(cfg, "group", event="switch", frm=cur, to=target,
                      silent_sec=silent, what=what, title=info.get("title_text"))
        return True
    except Exception:  # 配置读不出/记录失败等：当作没换，继续下一轮
        return False


def _send_plain(cfg, win, scale, text, wait=1.5):
    """发一条指令并确认回执，不等回复内容。"""
    with act.SEND_LOCK:
        _guard_chat(cfg, win)
        typed = act.type_into_composer(cfg, win, scale, text)
        confirm = act.confirm_sent(cfg, win, scale, text,
                                   pasted=bool((typed or {}).get("verified")))
        time.sleep(wait)
    return {"command": text, "ok": bool(confirm.get("ok")), "verified": typed["verified"]}


# ---- 技能共用冷却 + 连发（用户 2026-11-22）----
# 乱斗 / 世界boss 等非争霸活动共用一份技能冷却池（state.json 的 skill_cd：
# {a/q/w/e: 可再发时间戳}）。发技能前先看池子，冷却中的直接跳过，不再靠
# 「没回复 = 还在冷却」一条一条等回复超时；冷却好的技能一口气连发出去，
# 发完统一读一次回复判散场/击杀。争霸仍然只发「争霸技能」看面板冷却
# （各技能独立 5 分钟），但发完也把用掉的技能写进共用池，别的活动一起避开。
SKILL_CD_KEY = "skill_cd"


def _skill_cd_sec(cfg, kind=None):
    """技能冷却时长：活动自己的 <kind>.skill_cd_sec 优先，其次 skills.cd_sec。

    2026-11-23 起共用池只剩乱斗/争霸；世界boss 的独立池兜底也走这里，
    现配 120 秒（实测游戏 CD 只有 20~90 秒）。乱斗等没单独配的走
    skills.cd_sec（默认 300 秒）。
    """
    if kind:
        sec = cfg.raw.get(kind) or {}
        try:
            own = int(sec.get("skill_cd_sec") or 0)
        except (TypeError, ValueError):
            own = 0
        if own > 0:
            return own
    sec = cfg.raw.get("skills") or {}
    try:
        return int(sec.get("cd_sec", 300) or 300)
    except (TypeError, ValueError):
        return 300


def _free_skills(cfg):
    """无冷却、每轮必发的技能（默认 a = 神威斩），不写进共用池也不被它拦住。"""
    sec = cfg.raw.get("skills") or {}
    raw = sec.get("free_skills")
    if raw is None:
        raw = ["a"]
    return {str(s).strip().lower() for s in raw if str(s).strip()}


def _skills_ready(state, cfg, letters, now=None):
    """按共用冷却池分流：返回 (可发技能列表, [(技能, 剩余秒数), ...])。"""
    now = now or time.time()
    pool = (state.data.get(SKILL_CD_KEY) or {}) if state is not None else {}
    free = _free_skills(cfg)
    ready, cooling = [], []
    for key in letters:
        key = str(key).strip().lower()
        if not key:
            continue
        until = float(pool.get(key) or 0)
        if key in free or now >= until:
            ready.append(key)
        else:
            cooling.append((key, until - now))
    return ready, cooling


def _mark_skill_cd(state, cfg, letters, kind=None, now=None):
    """把刚发过的技能写进共用池；返回本次冷却到点的时间戳。"""
    if state is None:
        return None
    now = now or time.time()
    free = _free_skills(cfg)
    pool = dict(state.data.get(SKILL_CD_KEY) or {})
    until = now + _skill_cd_sec(cfg, kind)
    for key in letters:
        key = str(key).strip().lower()
        if key and key not in free:
            pool[key] = until
    state.data[SKILL_CD_KEY] = pool
    state.save()
    return until


def _reply_skill_cooling(reply, skill_key=None):
    """技能回复是否表示该技能在冷却（用户 2026-11-23：有 CD 字样=不可用）。

    命中任一即判冷却：面板式 `cd:HH:MM:SS`、`CD` 字样、`冷却中/还需等待`。
    但「造成伤害/暴击」等战斗文本优先——说明技能其实放出去了，不误判。
    """
    if not reply:
        return False
    # 真打出了伤害就不是冷却（面板可能附带旧 cd 行）
    if any(k in reply for k in ("造成", "伤害", "暴击", "击败", "击杀", "结算")):
        return False
    compact = reply.replace(" ", "")
    if re.search(r"[Cc][Dd][:：\s]*\d", compact) or re.search(r"[Cc][Dd]\d", compact):
        return True
    # 裸「CD」字样也算（如「该技能 CD」）；CD 后不是字母，避免误伤 cdkey 之类
    if re.search(r"[Cc][Dd](?![A-Za-z])", compact):
        return True
    if "冷却中" in compact or "技能冷却" in compact or "尚在冷却" in compact:
        return True
    return False


def _set_skill_cd(state, cfg, key, ready, kind=None, now=None):
    """按技能回复面板设置/清除单个技能的冷却（用户 2026-11-23）。

    ready=False（回复带 cd:）→ 写进共用池，本地计时兜底；
    ready=True（回复「可用」/数值）→ 清掉池记录，下一轮立即可发。
    与 _mark_skill_cd 的区别：这里由真实回复驱动，能修正本地计时偏差。
    """
    if state is None:
        return
    key = str(key).strip().lower()
    if not key or key in _free_skills(cfg):
        return
    now = now or time.time()
    pool = dict(state.data.get(SKILL_CD_KEY) or {})
    if ready:
        pool.pop(key, None)
    else:
        pool[key] = now + _skill_cd_sec(cfg, kind)
    state.data[SKILL_CD_KEY] = pool
    state.save()


# ---- 秘境 + 世界boss 共用技能冷却池（用户 2026-11-25）----
# 游戏里「秘境#a/q/w/e」和「boss#a/q/w/e」放的是同一组技能（神威斩/天帝之怒/
# 神恩浩荡/天道裁决），冷却是共用的：秘境放过 q，世界boss 的 q 也在冷却里。
# 用户明确：秘境、世界boss 的技能冷却时间共用，只有争霸不共用（争霸有自己的
# 「争霸技能」面板 cd:HH:MM:SS），乱斗保持现状用自己的 skill_cd。
# 共用池落在独立文件 .wxmacro/skill_cd_shared.json：秘境线程（mission.json）
# 与调度线程（state.json）各读各写，谁也别把对方的整块状态覆盖掉；读写都走
# 原子替换 + 进程锁，读到的真实面板 CD（cd:HH:MM:SS 墙钟到点）会覆盖本地兜底。
SHARED_SKILL_CD_FILE = "skill_cd_shared.json"
_shared_cd_lock = threading.RLock()


def _shared_cd_path(cfg):
    return os.path.join(cfg.state_dir, SHARED_SKILL_CD_FILE)


def _shared_skill_pool(cfg):
    """秘境+世界boss 共用池：{a/q/w/e: 可再发 Unix 时间戳}。"""
    try:
        with open(_shared_cd_path(cfg), "r", encoding="utf-8") as fh:
            raw = json.load(fh) or {}
        return {str(k): float(v) for k, v in raw.items()}
    except (OSError, ValueError, TypeError):
        return {}


def _save_shared_skill_pool(cfg, pool):
    path = _shared_cd_path(cfg)
    os.makedirs(cfg.state_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(pool, fh, ensure_ascii=False)
    try:
        os.replace(tmp, path)
    except OSError:
        # 原子替换被拒（沙箱/占用）时降级直写：技能冷却池写不进去会让所有战斗
        # 都卡在「冷却中」，宁可短暂非原子也要落盘。
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(pool, fh, ensure_ascii=False)
        try:
            os.remove(tmp)
        except OSError:
            pass


def _shared_skills_ready(cfg, letters, now=None):
    """按共用池分流，返回 (可发技能列表, [(技能, 剩余秒数), ...])。"""
    now = now or time.time()
    pool = _shared_skill_pool(cfg)
    free = _free_skills(cfg)
    ready, cooling = [], []
    for key in letters:
        key = str(key).strip().lower()
        if not key:
            continue
        until = float(pool.get(key) or 0)
        if key in free or now >= until:
            ready.append(key)
        else:
            cooling.append((key, until - now))
    return ready, cooling


def _mark_shared_skill_cd(cfg, letters, now=None):
    """刚发过的技能写进共用池（本地兜底，用 worldboss.skill_cd_sec）。"""
    now = now or time.time()
    free = _free_skills(cfg)
    with _shared_cd_lock:
        pool = _shared_skill_pool(cfg)
        until = now + _skill_cd_sec(cfg, "worldboss")
        for key in letters:
            key = str(key).strip().lower()
            if key and key not in free:
                pool[key] = until
        _save_shared_skill_pool(cfg, pool)
    return until


def _apply_shared_skill_board(cfg, blob, now=None):
    """用真实面板 CD 修正共用池；争霸面板与乱斗的 skill_cd 不受影响。"""
    now = now or time.time()
    board = parse_worldboss_skill_board_cd(blob, now=now)
    if not board:
        return board
    free = _free_skills(cfg)
    with _shared_cd_lock:
        pool = _shared_skill_pool(cfg)
        for key, (ready, until) in board.items():
            if key in free:
                continue
            if ready:
                pool.pop(key, None)
            elif until:
                pool[key] = until
        _save_shared_skill_pool(cfg, pool)
    return board


def parse_worldboss_skill_board_cd(blob, now=None):
    """连发回复里的「=====我的技能=====」→ {key: (可用?, 到点时间戳|0)}。

    实测（20261121 00:26:24 / 20261122 04:59:54 的 worldboss_attack raw）：
    `【神威斩】cd:00:26:44【天帝之怒】cd:00:26:50…【回血】可用`
    cd:HH:MM:SS 是墙钟到点时刻（当时只差 20~90 秒），不是剩余时长；
    「可用/可以」或 X/Y（Y>=X，实测是技能数值不是冷却）= 立即可放。
    面板里没出现该技能名 → 不返回该 key，交给本地计时兜底（旧逻辑把「没读到」
    一律判不可用并再压 600 秒，正是 e/w/q 长期被锁的原因）。
    """
    now = now if now is not None else time.time()
    out = {}
    if not blob:
        return out
    tm = time.localtime(now)
    now_sod = tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec
    compact = blob.replace(" ", "")
    for key, name in BOSS_SKILLS.items():
        i = compact.find(name)
        if i < 0:
            continue
        window = compact[i:i + 26]
        mcd = re.search(r"[Cc][Dd]\D{0,3}(\d{1,2})\D(\d{1,2})\D(\d{1,2})", window)
        mok = re.search(r"可用|可以", window)
        mnum = re.search(r"(\d+)[/／](\d+)", window)
        if mcd and (mok is None or mcd.start() < mok.start()):
            sod = int(mcd.group(1)) * 3600 + int(mcd.group(2)) * 60 + int(mcd.group(3))
            delta = sod - now_sod
            if delta < -3600:          # 跨天：23:59 时面板写 00:00:30
                delta += 86400
            out[key] = (delta <= 0, now + delta if delta > 0 else 0)
        elif mok or (mnum and int(mnum.group(2)) >= int(mnum.group(1))):
            out[key] = (True, 0)
        elif mnum:
            out[key] = (False, 0)     # Y<X 保守判冷却，但无到点时间 → 兜底不动
    return out


def _worldboss_skill_pool(state):
    """兼容旧调用：秘境+世界boss 共用池（已从 state.json 挪到独立文件）。"""
    cfg = getattr(state, "cfg", None)
    return _shared_skill_pool(cfg) if cfg is not None else {}


def _worldboss_skills_ready(state, cfg, letters, now=None):
    return _shared_skills_ready(cfg, letters, now=now)


def _mark_worldboss_skill_cd(state, cfg, letters, now=None):
    return _mark_shared_skill_cd(cfg, letters, now=now)


def _apply_worldboss_skill_board(state, cfg, blob, now=None):
    """用真实面板 CD 修正共用池（面板没列出的技能保持本地兜底）。"""
    return _apply_shared_skill_board(cfg, blob, now=now)


def _burst_send(cfg, win, scale, commands, gap=0.8):
    """技能连发：一条接一条发出去，每条只确认回执，不等机器人回复。

    冷却已经由共用池（_skills_ready）判断过，所以这里不再靠「没回复」逐条
    等超时——原先四个技能各等 10~20 秒，冷却中的还白等一整轮。
    """
    out = []
    with act.SEND_LOCK:
        for text in commands:
            item = {"command": text, "ok": False, "verified": False}
            # 2026-12-07 用户要求：发技能不要等、不要因为一条失败就整轮放弃。
            # 截图偶发失败（窗口最小化/远程接管）时先把微信拉回前台再补发这条，
            # 仍失败就记下来继续发剩下的技能，不让后面的技能被前面的异常拖死。
            for attempt in (0, 1):
                try:
                    _guard_chat(cfg, win)
                    typed = act.type_into_composer(cfg, win, scale, text)
                    confirm = act.confirm_sent(cfg, win, scale, text,
                                               pasted=bool((typed or {}).get("verified")))
                    item.update(ok=bool(confirm.get("ok")),
                                verified=typed["verified"])
                    item.pop("why", None)
                    break
                except Exception as exc:
                    item["why"] = str(exc)[:120]
                    if attempt == 0:
                        try:
                            capture.reveal_window(capture.owner_aliases(cfg))
                        except Exception:
                            pass
                        time.sleep(0.6)
            out.append(item)
            if gap:
                time.sleep(gap)
    return out


def _capture_lines(cfg, win):
    return ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))


def _pre_sky_block(cfg, win):
    """连发前记下最后一条回复，连发后据此只收新增的回复块。"""
    try:
        return _last_sky_block(_capture_lines(cfg, win), mentions=_reply_mentions(cfg))
    except Exception:
        return ""


def _own_cmd_index(lines, text):
    """在消息区 OCR 结果里找「自己刚发的那条指令」，返回行号（找不到 None）。

    changed=False 的只读查询靠它切时间线：只有它之后的 @ 块才算这次查询的
    回复。群里播报很密时，游戏面板常常夹在别人消息中间，只看最后一块读不到。
    """
    want = ocr.normalize(text)
    if not want:
        return None
    # 只认右侧气泡（自己发的），否则会把回复面板里同名的「=====争霸技能=====」
    # 当成自己那条，切点跑到回复后面去，反而读不到。
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    fallback = None
    for i in range(len(lines) - 1, -1, -1):
        if want not in ocr.normalize(lines[i].text):
            continue
        if lines[i].x > 0.55 * w:
            return i
        if fallback is None:
            fallback = i
    return fallback


def _sky_blocks(lines, mentions=None):
    """把消息区切成 @ 锚点开头的回复块（_last_sky_block 的多块版本）。"""
    idxs = [i for i, l in enumerate(lines) if RE_SKY_ANCHOR.match(ocr.normalize(l.text.strip()))]
    if not idxs:
        return []
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    blocks = []
    for n, i in enumerate(idxs):
        end = idxs[n + 1] if n + 1 < len(idxs) else len(lines)
        parts = []
        for l in lines[i:end]:
            if l.x > 0.55 * w:
                break
            if parts and "@" in l.text:
                break
            parts.append(l.text)
        if _anchor_owned(lines[i].text, mentions):
            blocks.append("".join(ocr.normalize(t) for t in parts))
    return blocks


# 争霸连发后只收内容确实在讲争霸的回复块。_sky_blocks 只按 @ 锚点切块，
# 别人发的秘境战斗/西行回复也会进候选（2026-11-22 事故：@蓝可乐 的秘境
# 战斗回复被记成争霸 reply），更糟的是真实「未应援」可能被 want 条数挤掉。
ZHENGBA_REPLY_HINTS = ("争霸", "奋勇", "出击", "阵营", "应援", "进攻", "积分")


def _is_zhengba_reply(block):
    return any(k in block for k in ZHENGBA_REPLY_HINTS)


def _collect_burst_replies(cfg, win, pre_block, want=4, settle=1.2, timeout=5.0, accept=None,
                           tail=0, ignore_fast=False):
    """连发技能后统一读一次消息区，返回本轮新增回复拼成的文本。

    收到 want 条新回复就立刻返回（不等满 timeout）；读不到（截图失败/OCR 空）
    返回空串——这里只用来判散场/击杀，读不到不该打断技能连发。
    accept: 可选内容过滤（如争霸只收含争霸关键词的块），None 表示全收。
    tail: 超时后额外把最后 tail 个块也拼进来。机器人对「活动已结束」的回复每轮
    都一模一样，按文本找 pre_block 会把新一轮同文回复误当成旧块（new 为空），
    导致永远判不到 halt；拼上最后几块兜底（2026-12-01 乱斗空刷的原因）。
    ignore_fast: 2026-12-18 用户：争霸必须读到「未应援/无法发起进攻」这条回复，
    快模式下也不缩短 settle/timeout（否则每轮读空，一整场白发技能）。
    """
    send_cfg = getattr(cfg, "send", None) or {}
    if hasattr(send_cfg, "get") and send_cfg.get("fast", False) and not ignore_fast:
        # 2026-12-11 用户：发技能「发完即走、不等回复」。快模式下只极短嗅探一次
        # 回复判散场/击杀，不再按 settle/timeout 长等。
        settle = min(settle, 0.1)
        timeout = min(timeout, 0.8)
    if settle:
        time.sleep(settle)
    mentions = _reply_mentions(cfg)
    deadline = time.time() + max(0.0, timeout)
    want = max(1, int(want))
    while True:
        try:
            blocks = _sky_blocks(_capture_lines(cfg, win), mentions=mentions)
        except Exception:
            return ""
        new = []
        if blocks:
            idx = -1
            if pre_block:
                for j in range(len(blocks) - 1, -1, -1):
                    if blocks[j] == pre_block:
                        idx = j
                        break
            new = blocks[idx + 1:] if idx >= 0 else blocks[-want:]
        if accept:
            new = [b for b in new if accept(b)]
        if len(new) >= want:
            return "".join(new)
        if time.time() >= deadline:
            extra = "".join(blocks[-int(tail):]) if tail else ""
            return "".join(new) + extra
        time.sleep(0.7)


# ---- 双修↔副本 12 小时状态机（用户 2026-11-23）----
# 规则（2026-12-06 用户确认）：
#   1) 2026-12-11 用户：只有「第二天凌晨窗口」（默认 00:00-06:00，dual.task_window_*）
#      且已跨天、打怪/合欢未完成时，才允许结束双修去做任务；其他时段一律不结束双修。
#   2) 满 12h 且不需要做任务 → 结束双修后继续双修（重新计时 12h）。
#   3) 副本中：打怪 + 合欢魔主当天都做完 → 立刻结束副本回双修（不再挂满 12h）。
# 状态存 state.data["dual_dungeon"] = {"phase": "dual"|"dungeon", "started_at": ts}。
DUAL_CYCLE_SEC = 12 * 3600
# 2026-12-01：双修/副本状态机两个入口（dungeon_loop 600s / dungeon_close 900s）
# 每 30 分钟会同时命中。切换后 5 分钟内不允许再次切换，避免对同一次状态切换
# 发两遍「结束副本/双修」。
DUNGEON_SWITCH_COOLDOWN_SEC = 300

# 游戏「状态」回复实测（2026-11-25）：
#   副本探索中 / 双修中(与【玩家255x】) / 当前未在副本中
#   「持续时长13小时41分钟」「持续时长7分钟」都出现过，OCR 常吃掉空格。
# 之前只按 state.data["dual_dungeon"] 的 phase 判，游戏里早已结束副本/双修时
# 本地还以为在挂机，于是 12h 到了也不收尾。现在以游戏状态为准。
RE_DD_HOURS = re.compile(r"持续时长\D{0,6}(\d+)\s*小时(?:\D{0,3}(\d+)\s*分钟)?")
RE_DD_MINUTES = re.compile(r"持续时长\D{0,6}(\d+)\s*分钟")


def parse_dd_status(blob):
    """从「状态」回复读挂机模式和已持续分钟数。

    返回 {"mode": "dungeon"|"dual"|"none"|None, "minutes": int|None, "blob": 原文}。
    模式读不出时返回 None，调用方必须保守跳过，不能凭本地状态乱发结束指令。
    """
    norm = ocr.normalize(blob or "")
    if "副本探索中" in norm:
        mode = "dungeon"
    elif "双修中" in norm:
        mode = "dual"
    elif "当前未在副本中" in norm or "未在副本" in norm:
        mode = "none"
    else:
        mode = None
    minutes = None
    m = RE_DD_HOURS.search(norm)
    if m:
        minutes = int(m.group(1)) * 60 + int(m.group(2) or 0)
    else:
        m = RE_DD_MINUTES.search(norm)
        if m:
            minutes = int(m.group(1))
    return {"mode": mode, "minutes": minutes, "blob": blob or ""}


def _dd_observe(cfg, win, scale):
    """查一次游戏状态；读不出时明确失败，不拿旧 phase 猜。"""
    blob = _query_reply(cfg, win, scale, "状态",
                        accept=lambda b: "状态" in b or "血量" in b or "副本" in b,
                        timeout=20, changed=False)
    obs = parse_dd_status(blob)
    if not blob or obs["mode"] is None:
        return None, "状态读不出，不擅自结束副本/双修"
    return obs, ""


# 副本占用回执（用户 2026-11-26 实测）：
#   ❌【龙霸天徒弟king】正在副本中，请先【结束副本】
# 2026-11-30 用户定：双修撞上它 → 不再 结束副本+重新双修 地空转（05:23-07:07
# 实测 15 轮死循环，结束副本解不开占用——占用指双修对象在他自己的副本里），
# 改为转入副本挂机（结束副本→开始副本→进入副本#层），状态机记 busy_enter=True。
# 2026-12-08 用户定：本号打怪/合欢已做完时也不许 waiting_dual 空等（不挂机白等
# 没经验）——一律转入副本挂机，至少挂 1h 再结束副本重试双修；仍被拒就再挂 1h。
# busy_dual_tried=True 标记「收尾双修被拒后转入的挂机段」，由它套用 1h 闸门。
BUSY_DUNGEON_WAIT_SEC = 3600
RE_DD_BUSY = re.compile(r"正在副本中|请先.{0,6}结束副本")


def parse_dd_busy(blob):
    """回执是不是「正在副本中，请先【结束副本】」这类占用提示。"""
    return bool(RE_DD_BUSY.search(ocr.normalize(blob or "")))


def _reply_mark(cfg, win):
    """记下屏幕上已有的 @ 回复块，事后只认新增的，避免把旧提示当成这次的回复。"""
    try:
        lines = ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
    except Exception:
        return None
    return set(_sky_blocks(lines))


def _peek_reply(cfg, win, mark=None, wait=1.2):
    """只读：等一小会儿取「新出现的」@ 回复（不发指令）。读不到/异常返回空串。

    mark=None（发送前没抓到屏）时退回读最后一块。群里 worldboss 伤害播报也是
    @ 开头的块，可能把目标回复挤到中间，所以新增块全部拼起来再判。
    """
    if wait:
        time.sleep(wait)
    try:
        lines = ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
    except Exception:
        return ""
    if mark is None:
        return _last_sky_block(lines)
    blocks = _sky_blocks(lines)
    new = [b for b in blocks if b not in mark]
    return "".join(new or blocks[-2:])


def _dd_dungeon_layer(cfg, win, scale, state=None):
    """按等级算副本层数（等级÷10，1~20 层）。

    2026-11-30 用户截图（100+ 级却发「进入副本#1」被拒「该副本对你来说太简单了」）：
    角色正在秘境战斗时「角色」回执会被播报顶掉读不出，旧逻辑直接回第 1 层，
    高等级号必被拦。改为：读不出时回退上次成功读到的等级缓存
    （state.data["daguai_layer"]，打怪任务一直在写），读到了就顺手刷新缓存；
    传 state=None 保持旧行为（打怪路径自带缓存逻辑，不重复写）。
    """
    level = 0
    try:
        role = parse_role(_query_reply(cfg, win, scale, "角色",
                                       accept=lambda b: "等级" in b, timeout=20))
        level = int(role.get("level", 0) or 0)
    except (TypeError, ValueError):
        level = 0
    if level <= 1 and state is not None:
        try:
            level = int((state.data.get("daguai_layer") or {}).get("level") or 0)
        except (TypeError, ValueError):
            level = 0
    if level <= 1:
        # 2026-12-03：状态缓存也没有（新装/换机后第一次）→ 再读本机等级台账，
        # 避免 100+ 级号盲发「进入副本#1」被「太简单了，请挑战更高层数」拦掉。
        lv, _ts = _ledger_level(cfg)
        if lv:
            level = int(lv)
    if level <= 0:
        return 1, 1
    layer = max(1, min(20, level // 10))
    if state is not None:
        state.data["daguai_layer"] = {"layer": layer, "level": level,
                                      "at": time.time()}
        state.save()
    return level, layer


def _dd_level_from_blob(blob):
    """从副本类回执里读等级/层数 → (level, layer)，读不出返回 (0, 0)。

    「进入副本【X】推荐等级:101~110 你的等级:106」优先用「你的等级」，
    没有时用推荐区间下限推层（101~110 → 第 10 层）。
    2026-12-19 新回执：「该副本对你来说太简单了，请挑战更高层数，目前等级都
    102了，应该进入副本#10」→ 优先按「应该进入副本#N」给层，等级按「等级都102」读。
    """
    b = (blob or "").replace(" ", "")
    m = re.search(r"应该进入副本[#＃]?(\d+)", b)
    hint_layer = max(1, min(20, int(m.group(1)))) if m else 0
    lv = 0
    for pat in (r"你的等级[：:](\d+)", r"等级都?(\d+)"):
        m = re.search(pat, b)
        if m:
            lv = int(m.group(1))
            break
    if hint_layer:
        return lv, hint_layer
    if lv > 1:
        return lv, max(1, min(20, lv // 10))
    m = re.search(r"推荐等级[：:](\d+)\s*[~～\-]\s*(\d+)", b)
    if m:
        lo = int(m.group(1))
        return 0, max(1, min(20, lo // 10))
    return 0, 0


def _dd_enter_dungeon(cfg, win, scale, state):
    """按等级选层并发送「进入副本#N」；被「太简单」拦下就抬层重发。

    2026-12-03 用户截图：等级没读出来时状态机盲发「进入副本#1」，
    机器人回「❌该副本对你来说太简单了，请挑战更高层数」，整轮挂机白费。
    这里发出的指令带回执：被拦就按回执里的「你的等级」重算层（没有则 +5 层
    递增），最多抬 3 次（1→6→11→16），并把学到的等级写回 daguai_layer 缓存，
    下一轮不会再从第 1 层开始。

    返回 (send_result, level, layer)。
    """
    level, layer = _dd_dungeon_layer(cfg, win, scale, state)
    cmd = "进入副本#%d" % layer
    pre = _pre_sky_block(cfg, win)
    sent = _send_plain(cfg, win, scale, cmd, wait=2.0)
    blob = _collect_burst_replies(cfg, win, pre, want=1, settle=1.0, timeout=6.0) or ""
    tries = 0
    while ("太简单" in blob or "更高层数" in blob) and tries < 3:
        tries += 1
        hinted_level, hinted_layer = _dd_level_from_blob(blob)
        if hinted_level <= 1:
            # 「太简单」回执本身不带等级 → 再查一次「角色」，多半这会儿能读到
            lv2, _layer2 = _dd_dungeon_layer(cfg, win, scale, state)
            if lv2 > 1:
                hinted_level = lv2
                hinted_layer = max(1, min(20, lv2 // 10))
        new_layer = hinted_layer if hinted_layer else min(20, layer + 5)
        if new_layer <= layer:
            new_layer = min(20, layer + 1)
        if hinted_level > 1:
            level = hinted_level
        layer = new_layer
        if state is not None:
            state.data["daguai_layer"] = {"layer": layer, "level": level,
                                          "at": time.time()}
            state.save()
        cmd = "进入副本#%d" % layer
        pre = _pre_sky_block(cfg, win)
        sent = _send_plain(cfg, win, scale, cmd, wait=2.0)
        blob = _collect_burst_replies(cfg, win, pre, want=1, settle=1.0,
                                      timeout=6.0) or ""
        record(cfg, "dd_enter_escalate", command=cmd, layer=layer,
               ok=bool(sent.get("ok")), raw=blob[:120])
    record(cfg, "dd_enter", command=cmd, layer=layer, level=level,
           ok=bool(sent.get("ok")) or "已切换到【" in blob, raw=blob[:120])
    return sent, level, layer


def _dd_crossed_day(started_at, now_ts):
    """挂机实际开始时间与当前时间是否已经跨过本地自然日。"""
    return (time.strftime("%Y-%m-%d", time.localtime(started_at))
            != time.strftime("%Y-%m-%d", time.localtime(now_ts)))


def _dd_sync_observation(state, obs, now_ts):
    """游戏状态纠偏；等待标记仅在游戏明确双修中时清除。"""
    dd = _dd_state(state, now_ts)
    if obs["mode"] in ("dungeon", "dual") and obs["minutes"] is not None:
        started = now_ts - obs["minutes"] * 60
    else:
        started = dd.get("started_at") or now_ts
    drifted = (dd.get("phase") != obs["mode"]
               or abs(started - float(dd.get("started_at") or started)) > 120)
    waiting = bool(dd.get("waiting_dual"))
    if obs["mode"] == "dual":
        if drifted or waiting:
            _dd_transition(state, "dual", started, waiting_dual=False)
    elif drifted:
        _dd_transition(state, obs["mode"], started, waiting_dual=waiting)
    return started, drifted


def _dd_daily_cap(cfg, name):
    for t in cfg.tasks:
        if t.get("name") == name:
            return int(t.get("daily_max") or 0)
    return 0


# 任务次数写本机台账 .wxmacro/task_counter.jsonl（2026-12-13 起不再写库）：
# 每个号各写自己那一行，控制台直接读就知道今天各做了几次。
# ① 所有带上限的计数都写（不只打怪/合欢）；② 用「设置的微信号昵称」
# （mission.reply_mentions，控制台覆盖优先）当 instance 区分，而不是主机名。
# 六界押注的 instance 机制与此独立。


def counter_instance(cfg):
    """次数统计用的实例标识 = 本机微信号昵称（去掉 @），读不到回退 instance_name。

    优先级：mission.json 的 cfg_override.reply_mentions（控制台「回复识别」改的）
      > config.yaml 的 mission.reply_mentions > ledgerdb.instance_name（主机名/instance.txt）
    昵称取第一个、去 @ 与空白；为空才回退。这样三台号在控制台次数表里直接显示
    「龙霸天/好运气/…」而不是 192 / mac 这种主机名。
    """
    mentions = []
    try:
        state_dir = getattr(cfg, "state_dir", "") or ""
        path = os.path.join(state_dir, "mission.json") if state_dir else ""
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                ov = (json.load(fh) or {}).get("cfg_override") or {}
            raw = ov.get("reply_mentions")
            if isinstance(raw, str):
                mentions = [x for x in (p.strip() for p in raw.split(",")) if x]
            elif isinstance(raw, (list, tuple)):
                mentions = [str(x) for x in raw]
    except Exception:
        mentions = []
    if not mentions:
        try:
            raw = (cfg.raw.get("mission") or {}).get("reply_mentions")
            if isinstance(raw, str):
                mentions = [x for x in (p.strip() for p in raw.split(",")) if x]
            elif isinstance(raw, (list, tuple)):
                mentions = [str(x) for x in raw]
        except Exception:
            mentions = []
    if mentions:
        # 2026-12-19：同一微信号在不同群的昵称不同（@飞龙在天 / @飞龙在天2），
        # 旧配置可能把它们连写成 "@飞龙在天2@飞龙在天" → 只认第一段，避免控制台
        # /日志上传把同一个号拆成多个微信号。
        name = ""
        for item in mentions:
            s = re.sub(r"^[@＠]+", "", str(item).strip())
            parts = [p for p in re.split(r"[\s,，、;；/@＠]+", s) if p]
            if parts:
                name = parts[0]
                break
        if name:
            return name[:32]
    return ledgerdb.instance_name(cfg)


def _zhengba_fire_on(cfg):
    """争霸允许「真发技能」的实例白名单；None = 没配置，保持老行为（全部发）。

    用户 2026-11-28：只有主号进攻，其他号只发「争霸技能」看冷却、不发 争霸#x。
    config 写法：``zhengba.fire_on: [mac]``（主机名或角色昵称都认，
    空列表 ``[]`` = 这台机子谁都不发，两台 VM 共用一份 windows/config.yaml 走这条）。
    """
    raw = (cfg.zhengba or {}).get("fire_on")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",")]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def _zhengba_can_fire(cfg):
    """本机是否有资格发 争霸#x：返回 ``(能不能发, 本机名字)``。"""
    allow = _zhengba_fire_on(cfg)
    names = []
    for fn in (ledgerdb.instance_name, counter_instance):
        try:
            val = str(fn(cfg) or "")
        except Exception:
            val = ""
        if val and val not in names:
            names.append(val)
    who = names[0] if names else "unknown"
    if allow is None:
        return True, who
    hit = [n for n in names if n in allow]
    return (bool(hit), hit[0] if hit else who)


def _counter_rows(cfg, state):
    """组装本机当日所有「有上限」的次数行：[(task_key, value, cap), ...]。

    · tasks 里带 daily_max 的任务 → state.task_sent_today(name)（发送成功才计数）
    · 合欢魔主 → 真实召唤成功次数 _hehuan_summons（查面板/补打不占额度）
    · 世界boss → 「今日已进攻 X/24」的 quota_used/quota_total（召唤次数）
    · 摘星兑换 → exchange_day_count / exchange_daily_max
    每一项都带 cap（上限），方便控制台显示「次数 / 上限」。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    for t in getattr(cfg, "tasks", []) or []:
        name = t.get("name")
        cap = int(t.get("daily_max") or 0)
        if not name or not cap:
            continue
        if name == "hehuan_mozhu":
            continue  # 合欢按真实召唤次数单独写，不用任务触发轮次
        if name == "daguai":
            # 游戏回执是真实完成次数；本地只是发送台账，漏记、多记都按游戏校准。
            gprog = _daguai_game_progress(state)
            if gprog:
                rows.append((name, int(gprog[0]), int(gprog[1]) or cap))
                continue
        rows.append((name, int(state.task_sent_today(name)), cap))
    # 合欢：真实召唤成功（游戏 5 次上限）
    hehuan_cap = _hehuan_cap(cfg)
    if hehuan_cap:
        rows.append(("hehuan", _hehuan_summons(state, today), hehuan_cap))
    # 世界boss：今日已进攻 X/24（召唤次数；攻击次数不限，不记）
    wb = state.data.get("worldboss") or {}
    if wb.get("day") == today and wb.get("quota_used") is not None:
        wb_total = int(wb.get("quota_total") or 0) or int(
            ((cfg.raw.get("worldboss") or {}).get("summon_max")) or 0)
        if wb_total:
            rows.append(("worldboss_summon", int(wb.get("quota_used") or 0), wb_total))
    # 摘星兑换：每日最多 exchange_daily_max 次
    zx = state.data.get("zhaixing_tower") or {}
    zx_cap = int((cfg.raw.get("zhaixing_tower") or {}).get("exchange_daily_max") or 0)
    if zx_cap and zx.get("day") == today:
        rows.append(("zhaixing_exchange",
                     int(zx.get("exchange_day_count") or 0), zx_cap))
    return rows


def _sync_counter(cfg, state, task=None, name=None):
    """把本机当日所有有上限的次数刷进本机台账；异常一律吞掉（台账不影响发送）。

    每次调用全量刷一遍（而不是只刷当前任务）：不同任务的计数会在对方的轮次里
    更新（如秘境探测补算打怪数），全量刷保证控制台看到的一直是最新值。
    """
    if state is None:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    who = counter_instance(cfg)
    for key, value, cap in _counter_rows(cfg, state):
        try:
            authoritative = key == "daguai" and _daguai_game_progress(state) is not None
            ledgerdb.set_counter(cfg, key, value, cap=cap, day=today, instance=who,
                                 authoritative=authoritative)
        except Exception:
            pass


_TASK_NOTE = {}           # task name -> (结论 key, 时间戳)，只压重复心跳，不落盘
_TASK_NOTE_SEC = 600      # 同任务同结论 10 分钟只记一条，避免刷屏


def _note_task_result(cfg, task, result):
    """把每轮任务的结论推进本机台账，用来区分「根本没跑」和「跑了但跳过」。

    2026-11-28：只有结果型台账（fire/halt）时，任务被窗口/群校验/门禁拦掉
    一行都不写，事后完全看不出是哪种情况。这里每轮收尾写一条 task 心跳
    （节流 10 分钟），控制台就能看到 status+why。
    """
    if not isinstance(result, dict):
        return
    name = str((task or {}).get("name") or "")
    status = str(result.get("status") or "")
    if not name or not status:
        return
    why = str(result.get("why") or "")[:140]
    key = status + "|" + why
    now = time.time()
    prev = _TASK_NOTE.get(name)
    if prev and prev[0] == key and now - prev[1] < _TASK_NOTE_SEC:
        return
    _TASK_NOTE[name] = (key, now)
    try:
        ledgerdb.append(cfg, "task", {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "task": name, "event": status, "status": status, "why": why,
        }, instance=counter_instance(cfg))
    except Exception:
        pass


def _dd_daguai_done(cfg, state, now_ts=None):
    """当天打怪是否已做完（次数达 daily_max）。

    2026-12-07：游戏战斗回执「今日打怪 X/8」优先——VM 上指令确认长期读不到，
    本地计数可能一直是 0，按游戏真实次数收尾，不再死等本地记满。"""
    gprog = _daguai_game_progress(state, now_ts)
    if gprog:
        return gprog[0] >= gprog[1]
    cap = _dd_daily_cap(cfg, "daguai")
    return bool(cap) and state.task_sent_today("daguai", now_ts) >= cap


def _note_daguai_game_progress(state, blob, now_ts=None):
    """战斗/状态回执「今日打怪 X/8」→ 校准游戏真实次数及本地台账。"""
    prog = parse_daily_progress(blob)
    n, cap = prog.get("daguai"), prog.get("daguai_cap")
    if n is None or not cap:
        return None
    day = time.strftime("%Y-%m-%d", time.localtime(now_ts or time.time()))
    state.data["daguai_game"] = {"date": day, "count": int(n), "cap": int(cap)}
    # 本地发送数可能高于真实完成数（回执丢失时仍会记发送）；必须允许向下校准，
    # 否则 safety.due 的 daily_max 会在剩余次数未打完时提前拦住任务。
    dt = state.data.setdefault("daily_tasks", {}).setdefault("daguai", {})
    dt[day] = int(n)
    return int(n), int(cap)


def _daguai_game_progress(state, now_ts=None):
    """当天游戏回执里的打怪进度 (count, cap)；没有/跨天返回 None。"""
    g = state.data.get("daguai_game") or {}
    day = time.strftime("%Y-%m-%d", time.localtime(now_ts or time.time()))
    if g.get("date") != day or not g.get("cap"):
        return None
    return int(g.get("count") or 0), int(g["cap"])


def _hehuan_cap(cfg):
    """今日可召唤次数（游戏内 5 次）：优先任务里的 max_summons，其次 daily_max。"""
    for t in cfg.tasks:
        if t.get("name") == "hehuan_mozhu":
            return int(t.get("max_summons") or t.get("daily_max") or 5)
    return 5


def _hehuan_summons(state, day):
    """今日**真实召唤成功**次数（不含查面板/补打这类空转轮次）。"""
    d = state.data.get("hehuan_day") or {}
    return int(d.get("summons") or 0) if d.get("date") == day else 0


def _hehuan_bump(state, day):
    d = state.data.get("hehuan_day") or {}
    if d.get("date") != day:
        d = {"date": day, "summons": 0}
        state.data["hehuan_day"] = d
    d["summons"] = int(d.get("summons") or 0) + 1
    return d["summons"]


def _hehuan_panel_quota(blob):
    """Boss 面板「今日剩余召唤次数:r/cap」→ (已用次数, cap)；读不出返回 None。"""
    text = ocr.normalize(blob or "").replace(" ", "")
    m = re.search(r"今日剩余召唤次数[：:]?(\d+)\s*/\s*(\d+)", text)
    if not m:
        return None
    remaining, total = int(m.group(1)), int(m.group(2))
    if total <= 0 or remaining > total:
        return None
    return total - remaining, total


# 合欢魔主回执识别（用户 2026-11-26）。踩过的坑：boss 面板里写着「下次召唤冷却：
# 30分钟」，旧逻辑把「冷却」当召唤失败，整晚只查面板不打，boss 从 00:00 活到 05:00。
# 现在：面板=我的 boss 在场；「你已有合欢魔主，请先完成当前战斗」= 上一场还没打完
# ——两种情况都不再重召唤，直接进技能循环打完。
_HEHUAN_ALIVE_KEYS = (
    "boss:合欢魔主", "boss：合欢魔主", "boss合欢魔主",
    "合欢魔主hp", "魔主hp", "剩余存活", "战斗指令",
    "已有合欢魔主", "请先完成当前战斗",
)
_HEHUAN_GONE_KEYS = ("没有你召唤", "已消散", "消散", "不存在", "已被击杀", "已被击败")
# 2026-12-18 用户：额度耗尽回执原文是「❌ ⚠️今日合欢魔主召唤次数已用尽（上限5次），
# 请明日0点重置后再来！」。OCR 偶发丢「用尽」两字，用这句专属措辞兜底。
_HEHUAN_EXHAUSTED_KEYS = ("今日合欢魔主召唤次数", "重置后再来")
_HEHUAN_REFUSE_KEYS = (
    "无法召唤", "召唤失败", "次数已用完", "次数用尽", "次数已用尽", "用尽", "用完",
    "召唤次数已达", "已达上限", "召唤冷却中", "不在召唤时间",
) + _HEHUAN_EXHAUSTED_KEYS
# 实测召唤成功也可能直接返回技能战报，不一定带「已召唤」；但「我的状态」等
# 无关回执绝不能落入成功兜底，否则会虚增次数并对不存在的 boss 空放技能。
_HEHUAN_SUMMON_OK_KEYS = ("已召唤", "召唤成功", "成功召唤", "boss累计伤害")


def _hehuan_boss_alive(blob):
    text = ocr.normalize(blob or "")
    return any(ocr.normalize(k) in text for k in _HEHUAN_ALIVE_KEYS)


def _hehuan_refused(blob):
    text = ocr.normalize(blob or "")
    return any(ocr.normalize(k) in text for k in _HEHUAN_REFUSE_KEYS)


def _hehuan_summon_succeeded(blob):
    text = ocr.normalize(blob or "")
    return any(ocr.normalize(k) in text for k in _HEHUAN_SUMMON_OK_KEYS)


def _hehuan_unschedulable_today(cfg, state, now_ts=None):
    """合欢任务今天还会不会被派发：停用或触发次数已达 daily_max 就不会。

    只有「不会再派发」时，残留的待打标记才允许当作失效（2026-12-17）。
    """
    task = next((t for t in cfg.tasks if t.get("name") == "hehuan_mozhu"), None)
    if task is None:
        return True
    ov = (state.data.get("task_cfg") or {}).get("hehuan_mozhu") or {}
    if ov.get("enabled", task.get("enabled", True)) is False:
        return True
    cap = int(task.get("daily_max") or 0)
    return bool(cap) and state.task_sent_today("hehuan_mozhu", now_ts) >= cap


def _dd_hehuan_done(cfg, state, now_ts=None):
    """当天合欢魔主是否已做完：还有 boss 没打完就不算完（先打完再收尾双修）。

    2026-12-17：满额后残留的待打标记（最后一只 boss 的击杀回执被 OCR 读丢，
    settle(False) 挂了 hehuan_boss_alive）在合欢任务今日已不再派发时永远清不掉，
    副本会一直不收尾、切不回双修。此时按残留处理：清标记并认定已完成。
    """
    today = time.strftime("%Y-%m-%d", time.localtime(now_ts or time.time()))
    full = _hehuan_summons(state, today) >= _hehuan_cap(cfg)
    if (state.data.get("hehuan_boss_alive") or "") == today:
        if not (full and _hehuan_unschedulable_today(cfg, state, now_ts)):
            return False
        state.data.pop("hehuan_boss_alive", None)
        state.save()
        record(cfg, "hehuan_alive_stale", date=today,
               why="召唤已满额且合欢任务今日不再派发，残留待打标记按失效处理")
    if (state.data.get("hehuan_halt") or "") == today:
        return True
    return full


def _dd_state(state, now_ts=None):
    """读取状态机状态；首次运行从旧 dungeon_loop/dungeon_close 触发时间推断当前阶段。"""
    now_ts = now_ts or time.time()
    dd = state.data.get("dual_dungeon") or {}
    phase, started = dd.get("phase"), dd.get("started_at")
    if phase in ("dual", "dungeon") and isinstance(started, (int, float)):
        dd["phase"], dd["started_at"] = phase, float(started)
        return dd
    loop_at = state.last_fire("dungeon_loop") or 0
    close_at = state.last_fire("dungeon_close") or 0
    if loop_at > close_at:
        phase, started = "dungeon", loop_at
    else:
        phase, started = "dual", close_at or now_ts
    dd = {"phase": phase, "started_at": float(started),
          "waiting_dual": bool(dd.get("waiting_dual"))}
    state.data["dual_dungeon"] = dd
    state.save()
    return dd


def _dd_transition(state, phase, started_at, busy_enter=None, busy_dual_tried=None,
                   waiting_dual=None):
    """写状态机；同 phase 默认沿用等待标记，普通换 phase 默认清除。"""
    dd = state.data.get("dual_dungeon") or {}
    prev_phase = dd.get("phase")
    if busy_enter is None:
        busy_enter = bool(dd.get("busy_enter")) if phase == dd.get("phase") else False
    if busy_dual_tried is None:
        busy_dual_tried = bool(dd.get("busy_dual_tried")) if phase == prev_phase else False
    if waiting_dual is None:
        waiting_dual = bool(dd.get("waiting_dual")) if phase == prev_phase else False
    changed_at = dd.get("changed_at") or 0
    if phase != prev_phase:
        # 只在实际换阶段时打时间戳；同 phase 的漂移纠正不重置冷却，
        # 否则两个入口交替「纠正」会一直互相续命、永远绕不开冷却。
        changed_at = time.time()
    state.data["dual_dungeon"] = {"phase": phase, "started_at": float(started_at),
                                  "busy_enter": bool(busy_enter),
                                  "busy_dual_tried": bool(busy_dual_tried),
                                  "waiting_dual": bool(waiting_dual),
                                  "changed_at": float(changed_at)}
    state.save()


def _dd_mark_waiting(state, now_ts=None):
    """记录等待双修，但不伪造游戏已确认的双修状态。"""
    dd = _dd_state(state, now_ts or time.time())
    dd["waiting_dual"] = True
    state.data["dual_dungeon"] = dd
    state.save()


def _dd_busy_to_dungeon(cfg, win, scale, state, steps, now_ts, why):
    """双修被「对方正在副本中」拒绝后的统一动作（用户 2026-12-08）：
    不空等双修——开始副本→进入副本挂机，记 busy_enter + busy_dual_tried，
    这段至少挂 BUSY_DUNGEON_WAIT_SEC(1h) 再结束副本重试双修（等对方打怪做完）。
    steps 里已带本轮已发的 双修/结束副本/结束双修 等步骤。"""
    steps.append(_send_plain(cfg, win, scale, "开始副本"))
    sent_enter, level, layer = _dd_enter_dungeon(cfg, win, scale, state)
    steps.append(sent_enter)
    _dd_transition(state, "dungeon", now_ts, busy_enter=True,
                   busy_dual_tried=True, waiting_dual=False)
    return {"status": "sent", "phase": "dungeon", "level": level, "layer": layer,
            "steps": steps, "why": why}


# 2026-12-17 用户（Windows 端）：打怪 8/8、合欢 5/5 都做完却整晚挂在副本里不切双修。
# 根因：「状态」回执读不出（虚拟机 OCR 长期读不到）时旧逻辑一律跳过，收尾分支永远
# 走不到；打怪/合欢又都因满额停发，三个任务一起空转。兜底：本号两项都完成 + 本地
# 记录在副本 + 不在「双修被拒后 1h 挂机」闸门内时，直接发「结束副本」+「双修」。
# 只发这两条、不碰「结束双修」，不会提前掐断双修；同一现场 10 分钟内不重复补发。
DD_FALLBACK_RETRY_SEC = 600


def _dd_unreadable_status_fallback(cfg, win, scale, state, now_ts, why):
    dd = state.data.get("dual_dungeon") or {}
    if dd.get("phase") != "dungeon":
        return {"status": "skipped", "why": why}
    if (dd.get("busy_dual_tried")
            and now_ts - float(dd.get("started_at") or 0) < BUSY_DUNGEON_WAIT_SEC):
        return {"status": "skipped",
                "why": why + "；双修被拒后的副本挂机未满 1h，暂不收尾"}
    if not (_dd_daguai_done(cfg, state, now_ts) and _dd_hehuan_done(cfg, state, now_ts)):
        return {"status": "skipped", "why": why}
    if now_ts - float(state.data.get("dd_fallback_at") or 0) < DD_FALLBACK_RETRY_SEC:
        return {"status": "skipped",
                "why": why + "；收尾指令 %d 秒内已补发过" % DD_FALLBACK_RETRY_SEC}
    steps = [
        _send_plain(cfg, win, scale, "结束副本"),
        _send_plain(cfg, win, scale, "双修"),
    ]
    state.data["dd_fallback_at"] = now_ts
    _dd_mark_waiting(state, now_ts)
    record(cfg, "dd_status_fallback", why="状态读不出，按已完成的打怪/合欢收尾切双修")
    return {"status": "sent", "phase": "waiting_dual", "steps": steps,
            "why": "「状态」读不出，但打怪+合欢已做完且本地记录在副本；"
                   "结束副本并发送双修，待游戏状态确认"}


def _run_dual_dungeon(cfg, win, scale, state):
    """推进双修↔副本状态机：dungeon_loop 与 dungeon_close 两个 routine 共用。

    2026-11-25 改为「先查游戏状态」：本地 phase 只作兜底。状态里写
    「当前未在副本中」就开始双修；副本/双修的 12 小时按游戏回复的
    「持续时长」算，避免游戏里早已结束而本地还以为在挂机。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    now_ts = time.time()
    # 2026-12-01：两个入口同时命中时，只允许第一个真正切换；后一个在冷却期内
    # 直接跳过（连「状态」都不发），避免同一分钟重复「结束副本/双修」。
    dd = state.data.get("dual_dungeon") or {}
    if now_ts - float(dd.get("changed_at") or 0) < DUNGEON_SWITCH_COOLDOWN_SEC:
        return {"status": "skipped",
                "why": "刚切换过双修/副本，%d 秒内不重复执行" % DUNGEON_SWITCH_COOLDOWN_SEC}
    obs, err = _dd_observe(cfg, win, scale)
    if obs is None:
        return _dd_unreadable_status_fallback(cfg, win, scale, state, now_ts, err)

    mode = obs["mode"]
    d_done = _dd_daguai_done(cfg, state, now_ts)
    h_done = _dd_hehuan_done(cfg, state, now_ts)
    # 2026-12-01 用户：打怪满 8 次、合欢魔主满 5 次后不再进副本挂机，只双修拿经验。
    tasks_done = d_done and h_done
    waiting = bool((state.data.get("dual_dungeon") or {}).get("waiting_dual"))
    if waiting and mode != "dual":
        if mode == "dungeon":
            steps = [_send_plain(cfg, win, scale, "结束副本")]
            return {"status": "sent", "phase": "dungeon", "waiting_dual": True,
                    "steps": steps,
                    "why": "本号任务已完成，仍在副本；只结束本号副本，等待对方结束副本后双修"}
        mark = _reply_mark(cfg, win)
        steps = [_send_plain(cfg, win, scale, "双修")]
        if parse_dd_busy(_peek_reply(cfg, win, mark)):
            # 2026-12-08 用户：不再空等双修，进副本挂机 1h 后再试。
            steps.append(_send_plain(cfg, win, scale, "结束副本"))
            return _dd_busy_to_dungeon(
                cfg, win, scale, state, steps, now_ts,
                "双修仍被对方副本占用，转入副本挂机 1h 后再结束副本重试，不再空等")
        return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                "why": "双修已发送，保留等待标记，待下轮游戏状态确认"}
    # 状态里没挂机：直接双修（用户 2026-11-25）。
    if mode == "none":
        mark = _reply_mark(cfg, win)
        steps = [_send_plain(cfg, win, scale, "双修")]
        if tasks_done:
            if parse_dd_busy(_peek_reply(cfg, win, mark)):
                # 2026-12-08 用户：打怪/合欢做完也不能空等，进副本挂机 1h 后再试双修。
                steps.append(_send_plain(cfg, win, scale, "结束副本"))
                return _dd_busy_to_dungeon(
                    cfg, win, scale, state, steps, now_ts,
                    "打怪/合欢已做完，双修被对方副本占用；转入副本挂机 1h 后再结束副本重试")
            _dd_mark_waiting(state, now_ts)
            return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                    "why": "打怪/合欢做完，双修已发送，待游戏状态确认"}
        if not parse_dd_busy(_peek_reply(cfg, win, mark)):
            _dd_transition(state, "dual", now_ts, waiting_dual=False)
            return {"status": "sent", "phase": "dual", "steps": steps,
                    "why": "状态显示当前未在副本挂机，开始双修"}
        # 2026-11-30 用户定：不再死磕双修。旧逻辑 结束副本→重新双修 实测每 7 分钟
        # 空转一轮（结束副本解不开占用，占用多半指双修对象徒弟king 在他自己的
        # 副本里），白刷一下午。改为：结束副本清场（无效也无害）→ 开副本进入
        # 挂机，收益照拿；打怪任务在副本里照常自愈执行。busy_enter=True →
        # 这段副本收尾只看 12h 满，不因打怪/合欢做完就立刻又去撞双修。
        steps.append(_send_plain(cfg, win, scale, "结束副本"))
        steps.append(_send_plain(cfg, win, scale, "开始副本"))
        sent_enter, level, layer = _dd_enter_dungeon(cfg, win, scale, state)
        steps.append(sent_enter)
        _dd_transition(state, "dungeon", now_ts, busy_enter=True, busy_dual_tried=False)
        return {"status": "sent", "phase": "dungeon", "level": level,
                "layer": layer, "steps": steps,
                "why": "双修被拒（正在副本中），转入副本挂机；打怪+合欢做完就结束副本回双修"}

    started, drifted = _dd_sync_observation(state, obs, now_ts)
    elapsed = obs["minutes"] * 60 if obs["minutes"] is not None else now_ts - started
    hours = elapsed / 3600.0
    full = elapsed >= DUAL_CYCLE_SEC
    crossed_day = _dd_crossed_day(started, now_ts)
    drift_note = "（已按游戏状态纠正本地记录）" if drifted else ""

    if mode == "dungeon":
        # 原来只有打怪+合欢都做完才收尾；现在满 12h 也必须结束副本（用户 2026-11-25）。
        # 2026-12-01 用户改规则：双修被拒转入的副本挂机，照常检查打怪+合欢，
        # 当天都做完就结束副本回双修（不再一律挂满 12h）。
        # 防死循环：收尾时双修再被拒会记 busy_dual_tried=True，这段挂机之后只在
        # 满 12h 才再试双修，不会「做完→双修被拒→再进副本→又做完」地空转。
        dd_now = state.data.get("dual_dungeon") or {}
        # 2026-12-08 用户：收尾双修被拒后转入的挂机段（busy_dual_tried=True），
        # 至少挂 1h 再结束副本重试双修——等对方打怪做完。1h 内即使本号打怪+合欢
        # 都做完也不收尾，避免「收尾→被拒→再进→又收尾」空转。
        if dd_now.get("busy_dual_tried") and not full and elapsed < BUSY_DUNGEON_WAIT_SEC:
            return {"status": "skipped",
                    "why": "对方仍在副本，本号副本挂机 %.1f/1h，满 1h 再结束副本重试双修%s" % (
                        elapsed / 3600.0, drift_note)}
        if dd_now.get("busy_enter") and not full and not tasks_done:
            return {"status": "skipped",
                    "why": "双修被拒转入的副本挂机中 %.1f/12h，打怪%s/合欢%s 未都做完，继续挂%s" % (
                        hours, "已完" if d_done else "未完",
                        "已完" if h_done else "未完", drift_note)}
        if not (full or tasks_done):
            return {"status": "skipped",
                    "why": "副本中 %.1f/12h，打怪%s/合欢%s 未都做完%s" % (
                        hours, "已完" if d_done else "未完",
                        "已完" if h_done else "未完", drift_note)}
        mark = _reply_mark(cfg, win)
        # 2026-12-01 用户：打怪、合欢都满额后不再进副本挂机，结束副本后只挂双修。
        if tasks_done:
            steps = [
                _send_plain(cfg, win, scale, "结束副本"),
                _send_plain(cfg, win, scale, "双修"),
            ]
            busy = parse_dd_busy(_peek_reply(cfg, win, mark))
            if busy:
                # 2026-12-08 用户：双修仍被对方副本占用 → 不空等，回副本挂机 1h 后再试。
                return _dd_busy_to_dungeon(
                    cfg, win, scale, state, steps, now_ts,
                    "打怪+合欢做完，结束副本后双修仍被对方副本占用；转入副本挂机 1h 后再试" + drift_note)
            _dd_mark_waiting(state, now_ts)
            return {"status": "sent", "phase": "waiting_dual", "steps": steps,
                    "why": "打怪+合欢做完，结束副本并已发送双修，待游戏状态确认" + drift_note}
        if full and not tasks_done:
            # 副本满 12h 且打怪/合欢任一未完 → 结束副本后立刻重开重进，
            # 不回双修；即使打怪已满，只剩合欢也不能提前收尾。
            steps = [
                _send_plain(cfg, win, scale, "结束副本"),
                _send_plain(cfg, win, scale, "开始副本"),
            ]
            sent_enter, level, layer = _dd_enter_dungeon(cfg, win, scale, state)
            steps.append(sent_enter)
            if parse_dd_busy(_peek_reply(cfg, win, mark)):
                # 结束副本没生效（回执还是「正在副本中」）→ 补发一轮，防死循环只补一次。
                steps += [
                    _send_plain(cfg, win, scale, "结束副本"),
                    _send_plain(cfg, win, scale, "开始副本"),
                    _send_plain(cfg, win, scale, "进入副本#%d" % layer),
                ]
            _dd_transition(state, "dungeon", now_ts)
            return {"status": "sent", "phase": "dungeon", "level": level,
                    "layer": layer, "steps": steps,
                    "why": "副本满 12h 且打怪/合欢未完，结束副本后重新进副本" + drift_note}
        steps = [
            _send_plain(cfg, win, scale, "结束副本"),
            _send_plain(cfg, win, scale, "双修"),
        ]
        if parse_dd_busy(_peek_reply(cfg, win, mark)):
            # 双修还是被拒（对方还在他自己副本里）→ 转入副本挂机，1h 后再试
            # （2026-12-08 用户：不再空等，也不再挂满 12h）。
            return _dd_busy_to_dungeon(
                cfg, win, scale, state, steps, now_ts,
                "收尾双修被拒（正在副本中），转入副本挂机，这段挂 1h 再试" + drift_note)
        _dd_transition(state, "dual", now_ts)
        reason = "副本满 12h 且打怪/合欢都做完，结束副本回双修" if full else "打怪+合欢做完，结束副本回双修"
        return {"status": "sent", "phase": "dual", "steps": steps,
                "why": reason + drift_note}

    # 2026-12-11 用户新规（覆盖 2026-12-03/06 的旧规则）：
    #   1) 只有「第二天凌晨窗口」内、已跨天、且打怪/合欢未完成，才允许结束双修去做任务；
    #      其他时间段一律不结束双修（未满 12h 更是一律不动）。
    #   2) 满 12h 且不需要做任务 → 结束双修后继续双修（重新计时 12h）。
    do_tasks = bool(crossed_day and not tasks_done and _dual_in_task_window(cfg, now_ts))
    if not full and not do_tasks:
        return {"status": "skipped",
                "why": "双修未满 12 小时（%.1f/12h），非凌晨任务窗口不结束%s" % (hours, drift_note)}
    mark = _reply_mark(cfg, win)
    steps = [_send_plain(cfg, win, scale, "结束双修")]
    if do_tasks:
        # 凌晨窗口内：打怪或合欢任一未完 → 开副本继续对应任务
        steps.append(_send_plain(cfg, win, scale, "开始副本"))
        sent_enter, level, layer = _dd_enter_dungeon(cfg, win, scale, state)
        steps.append(sent_enter)
        if parse_dd_busy(_peek_reply(cfg, win, mark)):
            # 「进入副本」被旧副本拦住 → 结束旧副本后重新开+进同一层（用户 2026-11-26）。
            steps += [
                _send_plain(cfg, win, scale, "结束副本"),
                _send_plain(cfg, win, scale, "开始副本"),
                _send_plain(cfg, win, scale, "进入副本#%d" % layer),
            ]
        _dd_transition(state, "dungeon", now_ts)
        reason = "凌晨窗口内双修满 12h" if full else "凌晨窗口内跨天未满 12h"
        return {"status": "sent", "phase": "dungeon", "level": level, "layer": layer,
                "steps": steps, "why": reason + "，开副本完成打怪/合欢" + drift_note}
    # 满 12h 且不需要做任务 → 再双修（重新计时 12h）
    steps.append(_send_plain(cfg, win, scale, "双修"))
    if parse_dd_busy(_peek_reply(cfg, win, mark)):
        # 2026-12-08 用户：对方还在副本 → 不空等，进副本挂机 1h 后再试。
        return _dd_busy_to_dungeon(
            cfg, win, scale, state, steps, now_ts,
            "双修满 12h 后续双修被对方副本占用，转入副本挂机 1h 后再试" + drift_note)
    _dd_mark_waiting(state, now_ts)
    return {"status": "sent", "phase": "waiting_dual", "steps": steps,
            "why": "双修满 12h，结束双修后继续双修（重新计时 12h）" + drift_note}


def _dual_in_task_window(cfg, now_ts=None):
    """第二天凌晨任务窗口：只有这段时间才允许结束双修去做打怪/合欢（用户 2026-12-11）。

    默认 00:00-06:00；可用 config 的 dual.task_window_start / task_window_end（HH:MM）调整，
    支持跨零点写法。窗口外：未满 12h 不结束双修，满 12h 也只续双修、不开副本。
    """
    raw = cfg.raw.get("dual") or {}

    def _hm(key, default):
        try:
            parts = str(raw.get(key, default)).split(":")
            return int(parts[0]) * 60 + int(parts[1])
        except Exception:
            h, m = default.split(":")
            return int(h) * 60 + int(m)

    start = _hm("task_window_start", "00:00")
    end = _hm("task_window_end", "06:00")
    lt = time.localtime(now_ts if now_ts is not None else time.time())
    cur = lt.tm_hour * 60 + lt.tm_min
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def _run_equip_strengthen(cfg, win, scale, state=None, task=None):
    """先查专属强化石，再按控制台装备优先级平均分配并逐件一键强化。"""
    sec = cfg.raw.get("equip_strengthen") or {}
    task = task or {}
    raw_slots = task.get("strengthen_slots")
    if raw_slots is None:
        raw_slots = sec.get("slots") or []
    try:
        slots = [int(x) for x in raw_slots]
    except (TypeError, ValueError):
        return {"status": "failed", "why": "强化装备序号配置非法"}
    slots = list(dict.fromkeys(s for s in slots if 1 <= s <= 14))
    if not slots:
        return {"status": "skipped", "why": "没配强化装备序号（页面勾选后保存）"}

    bag_cmd = str(sec.get("bag_cmd") or "背包#强化石").strip()
    tpl = str(sec.get("strengthen_cmd") or "专属一键强化#{slot}#{count}").strip()

    def _bag_reply(block):
        if not block:
            return False
        # 强化回执（成功/失败）也含「强化石」「背包持有」，旧 accept 会把它当成
        # 背包回复，再把「所需道具：专属强化石×N」读成持有量 → 0 颗也照发强化。
        if any(k in block for k in ("专属一键强化", "强化失败", "所需道具", "数量不足")):
            return False
        return any(k in block for k in ("强化石", "背包", "未找到", "没有"))

    bag_blob = _query_reply(
        cfg, win, scale, bag_cmd, accept=_bag_reply, timeout=20, changed=False)
    stones = parse_bag_strengthen_stones(bag_blob)
    if stones is None:
        return {"status": "failed", "why": "专属强化石数量读不出，停止装备强化"}
    if stones <= 0:
        return {"status": "skipped", "stones": 0, "why": "背包没有专属强化石，本轮不强化"}
    allocations = allocate_strengthen_counts(stones, slots)

    def _strengthen_reply(block):
        if not block:
            return False
        s = ocr.normalize(block)
        return any(k in s for k in STRENGTHEN_REPLY_KEYS)

    sent = []
    short_reply = ""
    for slot, count in allocations:
        cmd = tpl.format(slot=slot, count=count)
        reply = _query_reply(cfg, win, scale, cmd, accept=_strengthen_reply,
                             timeout=20, changed=True)
        sent.append({"slot": slot, "count": count, "command": cmd, "ok": bool(reply)})
        # 回执提示强化石数量不足：后面排队的强化发了也只会失败刷屏，立即停发
        if strengthen_reply_short_of_stones(reply):
            short_reply = reply
            break
    rest = len(allocations) - len(sent)
    record_ledger(cfg, "equip_strengthen", event="strengthen", stones=stones,
                  slots=slots, items=sent, stopped_for_stones=bool(short_reply),
                  not_sent=rest if short_reply else 0)
    why = "专属强化石 %d 个，按优先级分配 %s" % (
        stones, "、".join("%d号:%d次" % (x["slot"], x["count"]) for x in sent))
    if short_reply:
        why += "；回执提示专属强化石数量不足，已停发剩余 %d 个装备强化" % rest
    out = {"status": "sent", "stones": stones, "sent": sent, "why": why}
    if short_reply:
        out["stopped"] = True
    return out


def _run_zhenling_auto(cfg, win, scale, state=None, task=None):
    """一键觉醒阵灵（用户 2026-11-28）：背包数量 + 装备进度双闸门。

    流程：发「背包 阵灵」读各阵灵持有量 → 发「装备」读 10 槽觉醒进度 →
    只对「配置了装备序号 + 进度 < 阈值（默认65，等于也不发） + 对应阵灵
    持有量 > 阈值（默认20）」的槽位发「一键觉醒阵灵#序号#数量」。
    装备进度能读到就先记台账；背包读不出只停止自动觉醒，绝不靠猜消耗阵灵。
    实际发觉醒指令后再查一次装备，页面展示觉醒后的最新进度。
    """
    sec = cfg.zhenling or {}
    task = task or {}

    slots = task.get("awaken_slots")
    if slots is None:
        slots = sec.get("slots") or []
    try:
        slots = [int(x) for x in slots]
    except (TypeError, ValueError):
        return {"status": "failed", "why": "装备序号配置非法"}
    slots = [s for s in dict.fromkeys(slots) if 1 <= s <= 10]
    if not slots:
        return {"status": "skipped", "why": "没配装备序号（页面勾选后保存）"}

    def cfg_int(name, default):
        raw = task.get("awaken_" + name)
        if raw is None:
            raw = sec.get(name, default)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    count = cfg_int("count", 10)
    min_stock = cfg_int("min_stock", 20)
    max_progress = cfg_int("max_progress", 65)
    if count <= 0 or min_stock < 0 or not 0 <= max_progress <= 100:
        return {"status": "failed", "why": "数量/库存/进度阈值配置非法"}

    bag_cmd = str(sec.get("bag_cmd") or "背包 阵灵").strip()
    equip_cmd = str(sec.get("equip_cmd") or "装备").strip()
    tpl = str(sec.get("awaken_cmd") or "一键觉醒阵灵#{slot}#{count}").strip()

    bag_blob = _query_reply(cfg, win, scale, bag_cmd,
                            accept=lambda b: "阵灵" in b and ("背包" in b or "[" in b or "已使用" in b),
                            timeout=20, changed=False)
    stock = parse_bag_spirits(bag_blob)

    # 等完整装备面板再解析，避免半截回复把上一笔有效快照覆盖成“未读到”。
    equip_accept = lambda b: "指令提示" in b or "取下#序号" in b
    equip_blob = _query_reply(cfg, win, scale, equip_cmd,
                              accept=equip_accept, timeout=20, changed=False)
    pieces = parse_equip(equip_blob)
    if not pieces or not any(p.get("progress") is not None for p in pieces):
        return {"status": "failed", "why": "装备回复读不出阵灵进度"}
    if state is not None:
        record_ledger(cfg, "zhenling", event="progress", pieces=pieces)
    # 背包识别失败只停止自动觉醒，不影响上面的进度快照更新。
    if not stock:
        return {"status": "failed", "why": "背包阵灵数量读不出，停止自动觉醒", "pieces": pieces}

    by_slot = {p["slot"]: p for p in pieces}

    def spirit_stock(name):
        if name in stock:
            return stock[name]
        # OCR 偶尔把阵灵名多读/少读一个字；只有唯一候选时才认，避免把
        # 「天罡阵灵」误配到别的阵灵上导致误消耗
        hits = [n for n in stock if name in n or n in name]
        return stock[hits[0]] if len(hits) == 1 else None

    sent, skipped = [], []
    for slot in slots:
        p = by_slot.get(slot)
        if not p or not p.get("spirit") or p.get("progress") is None:
            skipped.append({"slot": slot, "why": "装备进度读不出"})
            continue
        progress, spirit = p["progress"], p["spirit"]
        if progress >= max_progress:
            skipped.append({"slot": slot, "progress": progress, "spirit": spirit,
                            "why": "觉醒%d%%≥%d%%，本人手动" % (progress, max_progress)})
            continue
        have = spirit_stock(spirit)
        if have is None:
            skipped.append({"slot": slot, "spirit": spirit, "why": "背包对应阵灵数量读不出"})
            continue
        if have <= min_stock:
            skipped.append({"slot": slot, "spirit": spirit, "have": have,
                            "why": "背包%s%d≤%d，保留不觉醒" % (spirit, have, min_stock)})
            continue
        if have < count:
            skipped.append({"slot": slot, "spirit": spirit, "have": have,
                            "why": "背包%s%d不够一次%d颗" % (spirit, have, count)})
            continue
        cmd = tpl.format(slot=slot, count=count, spirit=spirit)
        step = _send_plain(cfg, win, scale, cmd)
        sent.append({"slot": slot, "spirit": spirit, "progress": progress,
                     "have": have, "command": cmd, "ok": step["ok"]})

    if state is not None:
        record_ledger(cfg, "zhenling", event="awaken", items=sent, skipped=skipped,
                      count=count, min_stock=min_stock, max_progress=max_progress)
    if sent:
        # 觉醒前的 pieces 只用于门槛判断；再查一次，台账和页面才显示觉醒后的进度。
        refreshed = parse_equip(_query_reply(cfg, win, scale, equip_cmd,
                                             accept=equip_accept, timeout=20, changed=False))
        if any(p.get("progress") is not None for p in refreshed):
            pieces = refreshed
            if state is not None:
                record_ledger(cfg, "zhenling", event="progress", pieces=pieces)
    if not sent:
        return {"status": "skipped", "why": "没有满足条件的槽位", "skipped": skipped,
                "stock": stock, "pieces": pieces}
    return {"status": "sent", "sent": sent, "skipped": skipped,
            "stock": stock, "pieces": pieces}


def query_zhenling_progress(cfg, reason="manual-web"):
    """控制台「发送装备查进度」：只发一次「装备」把 10 槽觉醒进度写进台账。

    2026-12-19 用户：「阵灵觉醒进度（最近一次快照）」发送装备就能获得到，
    不用等定时任务。只查不发觉醒，复用 routine=zhenling 只读分支。
    """
    state = safety.State(cfg)
    win, img, scale = prepare(cfg, state)
    try:
        _ensure_chat(cfg, win, "zhenling_progress", img)
    except safety.WeChatLoggedOut as exc:
        return {"ok": False, "why": str(exc)}
    except safety.GuardError as exc:
        path = snapshot(cfg, win, "wrong-chat")
        record(cfg, "guard_wrong_chat", task="zhenling_progress",
               reason=str(exc), shot=path)
        return {"ok": False, "why": str(exc)}
    try:
        out = _run_routine(cfg, win, scale, "zhenling", state,
                           task={"name": "zhenling_progress", "routine": "zhenling"})
    except act.ActError as exc:
        act.release_all()
        path = snapshot(cfg, win, "act-fail")
        record(cfg, "act_failed", task="zhenling_progress", reason=str(exc), shot=path)
        return {"ok": False, "why": str(exc)}
    record(cfg, "routine", task="zhenling_progress", routine="zhenling", **out)
    pieces = out.get("pieces") or []
    ok = bool(pieces) and any(p.get("progress") is not None for p in pieces)
    return {"ok": ok, "why": "" if ok else (out.get("why") or "装备回复读不出阵灵进度"),
            "pieces": pieces}


# ---- 每满 10 级领奖（用户 2026-11-28）----
LEVEL10_STEP = 10


def _ledger_level(cfg):
    """台账里最新的角色等级 → (level, ts)。

    只读本机 ``.wxmacro/level.jsonl``：也没有共享库可合并，别的号等级不同，
    混进来会拿错档位（本机 105 级、别号 130 级 → 误判到档去领）。
    """
    path = os.path.join(cfg.state_dir, "level.jsonl")
    if not os.path.exists(path):
        return None, ""
    level, ts = None, ""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict):
                    continue
                try:
                    lv = int(row.get("level") or 0)
                except (TypeError, ValueError):
                    continue
                if lv <= 0:
                    continue
                when = str(row.get("ts") or "")
                if when >= ts:
                    level, ts = lv, when
    except OSError:
        return None, ""
    return level, ts


def _ledger_claim_state(cfg):
    """台账里「已领到第几档」和最后一次领取日期 → (claimed, last_day)。

    state.json 是整份覆盖写，控制台手动执行用的 State 实例和调度线程的实例会
    互相盖掉（2026-11-28 实测：手动跑完 level10.level 被调度线程的旧快照冲掉）。
    台账是追加写的，不会被覆盖，所以已领档位以台账为准，state 只是缓存。
    """
    path = os.path.join(cfg.state_dir, "level.jsonl")
    claimed, last_day = 0, ""
    if not os.path.exists(path):
        return claimed, last_day
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict) or row.get("event") != "claim":
                    continue
                try:
                    lv = int(row.get("claimed") or 0)
                except (TypeError, ValueError):
                    continue
                claimed = max(claimed, lv)
                last_day = max(last_day, str(row.get("ts") or "")[:10])
    except OSError:
        return claimed, last_day
    return claimed, last_day


def _run_level10(cfg, win, scale, state, task=None):
    """每满 10 级领一次：08:00 先读台账等级，到档才发「领取10级奖励」。

    用户 2026-11-28：100 级及以下已领完，下一次 110 级；等级可以发「角色」查，
    查到的写进本机台账（level.jsonl），以后每天先读台账再决定，
    不用每天盲发一条（没到档发了也是白刷屏）。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    day = time.strftime("%Y-%m-%d")
    d = state.data.setdefault("level10", {})
    # 100 级及以下已领（用户 2026-11-28）；已领档位以台账为准（state 会被别的
    # 线程的旧快照覆盖，见 _ledger_claim_state）
    led_claimed, led_day = _ledger_claim_state(cfg)
    claimed = max(int(d.get("claimed") or 0), led_claimed, 100)
    if d.get("claim_day") == day or led_day == day:
        return {"status": "skipped", "why": "今天已经领过（到 %d 级档）" % claimed}

    level, ts = _ledger_level(cfg)
    source = "台账"
    if not level or ts[:10] != day:
        # 台账没有今天的等级：发「角色」查一次并入库（每天最多这一条查询）
        blob = _query_reply(cfg, win, scale, "角色",
                            accept=lambda b: "等级" in b, timeout=20, changed=False)
        role = parse_role(blob or "")
        level = role.get("level")
        source = "角色"
        if not level:
            record(cfg, "level10", action="failed", why="角色等级读不出",
                   reply=(blob or "")[:120])
            return {"status": "failed", "why": "角色等级读不出（台账也没有今天的）"}
        record_ledger(cfg, "level", event="level", level=level, source="角色",
                      blob=(blob or "")[:200])
        d["level"] = level
        state.save()

    next_at = claimed + LEVEL10_STEP
    if level < next_at:
        record(cfg, "level10", action="skip", level=level, claimed=claimed,
               next_at=next_at, source=source)
        return {"status": "skipped",
                "why": "角色 %d 级，%d 级档已领，%d 级才发（等级来源：%s）"
                       % (level, claimed, next_at, source),
                "level": level, "next_at": next_at}

    reply = _query_reply(cfg, win, scale, "领取10级奖励", accept=lambda b: True,
                         timeout=15, attempts=1)
    text = ocr.normalize(reply or "")
    bad = re.search(r"(已领取|已经领取|领取过|等级不足|未达到|未满足|不满足|无法领取)", text)
    if bad:
        # 游戏说没到档/已领过：不记已领，明天按台账再判（可能台账等级偏大）
        record(cfg, "level10", action="skipped", level=level, reply=(reply or "")[:120])
        return {"status": "skipped", "level": level,
                "why": "回执「%s」，这次不算领取" % bad.group(1)}
    if not reply:
        return {"status": "sent-unconfirmed", "level": level,
                "why": "「领取10级奖励」没有回复，明天再按台账判断"}

    # 一次只提一档（110 → 120 …）：万一等级跳了两档，明天再来一次，避免重复领
    d["claimed"] = next_at
    d["claim_day"] = day
    d["level"] = level
    d["at"] = time.time()
    state.save()
    record(cfg, "level10", action="claim", level=level, claimed=d["claimed"],
           reply=(reply or "")[:120])
    record_ledger(cfg, "level", event="claim", level=level, claimed=d["claimed"],
                  reply=(reply or "")[:200])
    return {"status": "sent", "level": level, "claimed": d["claimed"],
            "why": "角色 %d 级，已领 %d 级奖励，下次 %d 级"
                   % (level, d["claimed"], d["claimed"] + LEVEL10_STEP)}


# ---- 灵植园开发（用户 2026-11-29）----
# 11:21 真实回执教训：页脚「指令：…」是常驻帮助文本，一键种植#灵植#阶、
# 开垦#土地序号 都是占位符，绝不能当提示执行。查园动作改用正文结构化判定：
#   灵植【名】生长中 x% / 成熟：N分钟后 → 生长中；已成熟等其余文案 → 待收
GARDEN_SPY_PREFIX = ("偷",)   # 查探回执只认「偷…」提示（别人园子不能收获/开垦）
RE_GARDEN_HINT = re.compile(r"【([^】]{1,24})】")
RE_GARDEN_PLOT = re.compile(r"【(聚灵草|血灵花|玄阳果|九转莲)】\s*([^\n【]{0,30})")
# 12:31 实测教训：\s* 会跨行吞数字——「可开垦上限：6」下一行若是别的数字
# 就读成 67/613。数字必须与标签同一行；且园子总共 24 块地，超出即误读。
RE_GARDEN_LANDS = re.compile(r"土地[:：][ \t]*(\d{1,2})[ \t]*/[ \t]*\d{1,2}")
RE_GARDEN_CAP = re.compile(r"可开垦上限[:：][ \t]*(\d{1,2})")

# 灵植商店购买序号（用户 2026-11-29 官方指令：1聚灵草 2血灵花 3玄阳果 4九转莲）
GARDEN_PLANT_SEQ = {"聚灵草": 1, "血灵花": 2, "玄阳果": 3, "九转莲": 4}
# 缺种子回执：种子/灵植词 与 匮乏词共现（间隔≤12字），避免「无法」等单字词误判。
# 真实「没种子」文案还没见过，先宽匹配；如误判可在 garden.seed_lack_keywords 补关键词。
RE_GARDEN_SEED_LACK = re.compile(
    r"(种子|灵植|聚灵草|血灵花|玄阳果|九转莲)[^\n]{0,12}(不足|不够|缺少|没有|耗尽|用尽|为零)"
    r"|(不足|不够|缺少|没有|耗尽|用尽|为零)[^\n]{0,12}(种子|灵植|聚灵草|血灵花|玄阳果|九转莲)")

# 2026-12-15 用户：种几块地可配置（garden.plant_lands），逐块种需要空地序号。
# 真实面板「① 普通土地\n【空闲】可种1～1阶」，序号圈号①-⑳/㉑-㉔或数字都认。
RE_GARDEN_IDLE_PLOT = re.compile(r"([①-⑳㉑-㉔]|\d{1,2})\s*普通土地\s*\n?\s*【?空闲】?")
GARDEN_MAX_PLOT = 24   # 园子总共 24 块地（序号①-㉔），超出必是误读


# 缺种子回执里的数量信息：「【聚灵草种子】不足，需要7（当前1)」（真实回执）
RE_GARDEN_SEED_NEED = re.compile(r"需要\s*(\d+)[^\d]{0,8}当前\s*(\d+)")


def _garden_seed_buy_qty(seed_qty, st, rr, plant_lands, planted):
    """购买数量：seed_qty>0 用固定值；<=0 = 按空地自动算（2026-12-16 用户）。
    一键模式：优先按缺种子回执「需要X（当前Y)」补差 X-Y（买缺的那部分），
    回执读不出数量就按当页空地数；逐块模式：买本轮剩余待种块数（含失败这块）。
    """
    if seed_qty > 0:
        return seed_qty
    if plant_lands > 0:
        return max(1, plant_lands - planted + 1)
    m = RE_GARDEN_SEED_NEED.search(rr or "")
    if m:
        return max(1, int(m.group(1)) - int(m.group(2)))
    return max(1, st["idle"])


def _garden_plot_no(token):
    """土地序号 token → 数字；圈号①-⑳=1-20、㉑-㉔=21-24，认不出返回 None。"""
    # isdigit() 对圈号①也返回 True 而 int() 不认，必须先限 ASCII
    if token.isascii() and token.isdigit():
        return int(token)
    o = ord(token)
    if 0x2460 <= o <= 0x2473:
        return o - 0x2460 + 1
    if 0x3251 <= o <= 0x3254:
        return o - 0x3251 + 21
    return None


def _garden_plant_accept(b):
    """种植/一键种植回执的 accept（逐块与一键共用）。

    2026-12-15：「命令错误」是游戏对非法地块号的回执，必须读出记账，
    否则日志只记「读不出」，种植#81/#87 这类误读查不出来。
    """
    return any(k in b for k in ("种植", "种子", "灵植", "不足", "缺少", "没有", "成功", "错误"))


def _garden_page_state(blob):
    """解析「我的灵植园」正文（自动剔除页脚指令列表）。

    返回 mature（待收灵植数）/ growing（生长中数）/ idle（空闲可种块数）/
    idle_plots（空闲地序号列表，逐块种植用）/ pest（虫害）/
    lands（已开垦块数）/ cap（可开垦上限）。
    """
    body = (blob or "").split("指令：", 1)[0]   # 页脚从「指令：」开始，剔除
    lands = RE_GARDEN_LANDS.search(body)
    lands_no = int(lands.group(1)) if lands else None
    cap = RE_GARDEN_CAP.search(body)
    cap_no = int(cap.group(1)) if cap else None
    # 2026-12-15 实测（种植#81/种植#87 被游戏回「命令错误」）：OCR 丢换行，
    # 「可开垦上限:8」与下一行「1普通土地【空闲】」粘成「可开垦上限:81普通土地」，
    # 上限读成 81、地块号也读成 81。上限 ≤24，多出的末位是地块号，逐个剥掉。
    while cap_no is not None and cap_no > GARDEN_MAX_PLOT:
        cap_no //= 10
    # 2026-12-15：空地【空闲】可种1～1阶。用裸词「空闲」计数（带不带【】都中），
    # 抗 OCR 括号抖动；页脚指令列表无此词，不会误计。
    idle = body.count("空闲")
    idle_plots = []
    for m in RE_GARDEN_IDLE_PLOT.finditer(body):
        token = m.group(1)
        no = _garden_plot_no(token)
        # 同上粘连：「上限:8」+「1普通土地【空闲】」→ token 读成 81。地块号是
        # 末位数字且必 ≤ 已开垦块数，2 位数字超出时取末位（81→1、87→7）。
        if (no and lands_no and no > lands_no
                and token.isascii() and len(token) == 2):
            no = int(token[-1])
        # 认不出 / 超出 24 块 / 超出已开垦范围的地块绝不盲发指令
        if (not no or no > GARDEN_MAX_PLOT
                or (lands_no and no > lands_no)
                or no in idle_plots):
            continue
        idle_plots.append(no)
    mature = growing = 0
    for _, seg in RE_GARDEN_PLOT.findall(body):
        seg = seg.strip()
        if not seg:
            continue
        if "生长中" in seg or "分钟后" in seg or "小时后" in seg:
            growing += 1
        else:                       # 已成熟 / 可收获 / 100% 等非生长文案
            mature += 1
    return {"mature": mature, "growing": growing, "idle": idle,
            "idle_plots": idle_plots,
            # 「灵虫来袭」为 2026-11-29 22:39 真实回执文案（此前只认「虫害」等自造词，
            # 真实页面有虫不会除虫）
            "pest": any(k in body for k in ("虫害", "害虫", "生虫", "长虫", "灵虫")),
            "lands": lands_no,
            "cap": cap_no}


def _garden_exec_hints(cfg, win, scale, blob, executed,
                       prefixes=GARDEN_SPY_PREFIX):
    """从游戏回执里提取【指令】提示并执行（前缀白名单 + 本轮去重）。

    现只用于「查探灵植园」回执（偷菜提示）；查园页脚是常驻帮助文本，
    一律走 _garden_page_state 结构化解析，不再做提示扫描。
    """
    sent = []
    for m in RE_GARDEN_HINT.finditer(blob or ""):
        cmd = m.group(1).strip()
        if (not cmd or cmd in executed
                or not cmd.startswith(prefixes)):
            continue
        executed.add(cmd)
        r = _send_plain(cfg, win, scale, cmd, wait=2.0)
        sent.append({"cmd": cmd, "ok": bool(r.get("ok"))})
    return sent


def _garden_seed_short(blob, cfg=None):
    """判定「一键种植」回执是否在提示缺种子（2026-11-29 用户：缺则去商店买）。

    双重判定：内置正则（种子/灵植词+匮乏词共现）或 gardan.seed_lack_keywords
    里配置的关键词命中。回执读不出返回 False（不盲买）。
    """
    if not blob:
        return False
    if RE_GARDEN_SEED_LACK.search(blob):
        return True
    cfg = cfg or {}
    extra = (cfg.raw.get("garden") or {}).get("seed_lack_keywords") or [] \
        if hasattr(cfg, "raw") else []
    return any(kw and kw in blob for kw in extra)


def _garden_bag_seed_count(blob, plant):
    """「背包#植物」回执 → 该种子持有数；读不出返回 None（不猜）。

    2026-12-17 用户：购买种子前先发「背包#种子名称」查看有没有，再决定买多少。
    兼容回执格式（参考背包阵灵/驯灵符/摘星令）：
      [N]聚灵草种子(25) / 聚灵草种子×8 / 聚灵草种子 x8 / 聚灵草种子(8)
      没有/暂无/未找到/背包为空 + 植物名 = 0
      没有「种子」后缀时直接匹配植物名（防游戏只写「聚灵草(8)」）。
    """
    if not blob:
        return None
    s = ocr.normalize(blob)
    if not s:
        return None
    seed_name = "%s种子" % plant
    if any(k in s for k in ("没有", "暂无", "未找到", "背包为空", "无物品")) \
            and (plant in s or seed_name in s):
        return 0
    for name in (seed_name, plant):
        m = re.search(re.escape(name) + r"[】\]\s]*[(（x×*]\s*(\d{1,4})", s)
        if m:
            return int(m.group(1))
    return None


def _garden_buy_seed(cfg, win, scale, plant, tier, qty, executed, steps):
    """回执提示缺种子 → 先查背包再补货（用户 2026-11-29 / 2026-12-17）。

    流程（2026-12-17 用户：购买种子前先发「背包#种子名称」查看有没有再购买）：
    1. 发「背包#植物」读持有数，记录到 steps.bag_seed；
    2. 持有数 ≥ qty（够这一次补种）→ 跳过购买，直接补一键种植；
       持有数不足 / 读不出 → 按原逻辑发「购买灵植#阶#序号#数量」买 qty 颗；
    3. 购买成功（或跳过购买）后立刻补发「一键种植#灵植#阶」，本轮就种上。
    序号从 GARDEN_PLANT_SEQ 映射（默认聚灵草=1）。买种子是「自动花金币」动作，
    仅在明确缺种子回执 + 背包确实不够时触发。
    """
    seq = GARDEN_PLANT_SEQ.get(str(plant), 1)

    # 1) 先查背包种子持有数（2026-12-17 用户）
    bag_cmd = "背包#%s" % plant
    bag_blob = _query_reply(
        cfg, win, scale, bag_cmd,
        accept=lambda b: (plant in b or "背包" in b or "没有" in b
                          or "暂无" in b or "未找到" in b),
        timeout=12, changed=False)
    have = _garden_bag_seed_count(bag_blob, plant)
    steps.append({"step": "bag_seed", "cmd": bag_cmd, "have": have,
                  "reply": (bag_blob or "读不出")[:120]})

    # 2) 背包够就跳过购买，不够/读不出才买
    if have is not None and have >= qty:
        steps.append({"step": "seed_buy",
                      "skipped": "背包已有%d颗>=%d，不再购买" % (have, qty)})
    else:
        cmd = "购买灵植#%d#%d#%d" % (tier, seq, qty)
        if cmd in executed:
            return
        executed.add(cmd)
        r = _send_plain(cfg, win, scale, cmd, wait=2.0)
        steps.append({"step": "seed_buy", "cmd": cmd, "ok": bool(r.get("ok"))})
        if not r.get("ok"):
            return
        # 按灵植商店单价 × 数量记实际支出，纳入金币收支合计。
        record_ledger(cfg, "goldshop", event="buy", item=plant, qty=qty,
                      gold=stats.goldshop_amount(plant, qty), cmd=cmd)

    # 3) 买完/已有 → 立刻补发「一键种植#灵植#阶」（与 replant_cmd 同格式）。
    #    原 replant_cmd 已在 executed 里（缺种子那次），这里绕过 executed 直接
    #    重发，步骤名 replant_after_buy 便于日志区分。
    replant = "一键种植#%s#%d" % (plant, tier)
    rr = _query_reply(cfg, win, scale, replant,
                      accept=_garden_plant_accept,
                      timeout=15, changed=False)
    steps.append({"step": "replant_after_buy", "cmd": replant,
                  "reply": (rr or "读不出")[:120]})


def _run_garden(cfg, win, scale, state=None, task=None):
    """灵植园护理（用户 2026-11-29，覆盖查园收获/补种/偷菜/升级/炼丹）：

    1. 「查探灵植园」：30 分钟游戏冷却与任务间隔对齐；查到成熟可偷的
       灵植时回执带【偷…】指令提示 → 自动执行；
    2. 「我的灵植园#1~#pages」逐页查（garden.pages，默认 4；用户 2026-11-29
       21:47 只查第 1 页），正文结构化解析（页脚「指令：…」帮助文本剔除）：
       有成熟灵植 → 收获；有虫害 → 除虫；已开垦 < 可开垦上限（≤24 才可信）
       且 garden.reclaim 未关 → 开垦#下一块；
    3. 收获后、或见到【空闲】空地（2026-12-15 修复：此前只在有成熟时补种，
       全空地会永远不发一键种植/买种子，种植链死锁）补种，方式二选一：
       - garden.plant_lands=0（默认）：发「一键种植#灵植#阶」全种，每轮一次；
       - garden.plant_lands=N：逐块发「种植#土地序号#灵植#阶」（序号取面板
         空地编号，读不出序号的不盲种），本轮累计最多种 N 块；
       种植回执提示缺种子 → garden.seed_buy 未关时去灵植商店买
       「购买灵植#阶#序号#数量」（数量 garden.seed_qty 默认 6；
       2026-12-15 商店实价：聚灵草 50万/血灵花 100万/玄阳果 150万/
       九转莲 200万 金币一颗，土地档位必须不低于种子阶才能种植），
       买后本轮停种，下一轮见空地再续；
       序号聚灵草=1/血灵花=2/玄阳果=3/九转莲=4；
       补种后统一补发一次「除虫」（2026-12-15 用户：种植完还要除虫；
       2 小时成熟，下一轮 interval 到点先收获再补种，循环闭环）；
    4. 每日各一次：「灵植园升级」（garden.land_upgrade 可关）、
       「炼丹#破界丹」（garden.pill 可关）；用户 21:47 两个都关——没钱升级。
    回执读不出不盲发指令，全部动作记 record/台账，方便对着日志调参。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    day = time.strftime("%Y-%m-%d")
    gd = state.data.setdefault("garden_day", {})
    if gd.get("date") != day:
        gd.clear()
        gd["date"] = day
    # 2026-12-15 用户：种什么/购买种子/种几块地做成可配置，且控制台卡片能直接改
    # （覆盖存 state.task_cfg，None=回退 config.yaml 的 garden 段）。
    garden_cfg = dict(cfg.raw.get("garden") or {})
    for key in ("plant", "tier", "seed_buy", "seed_qty", "plant_lands"):
        if task and task.get(key) is not None:
            garden_cfg[key] = task[key]
    pages = int(garden_cfg.get("pages") or 4)
    executed = set()
    steps = []

    # 1) 查探偷菜
    spy = _query_reply(cfg, win, scale, "查探灵植园",
                       accept=lambda b: "灵植园" in b or "成熟" in b or "偷" in b,
                       timeout=20, changed=False)
    if spy:
        steps.append({"step": "spy", "reply": spy[:120]})
        for s in _garden_exec_hints(cfg, win, scale, spy, executed):
            steps.append({"step": "spy_exec", **s})

    # 2) 查园翻页：结构化解析正文（页脚指令列表已剔除），只做有依据的动作：
    #    有成熟灵植 → 收获 + 一键种植#灵植#阶 补种；有虫害 → 除虫；
    #    已开垦 < 可开垦上限 → 开垦#下一块。本轮去重，绝不发占位符指令。
    plant = str(garden_cfg.get("plant") or "聚灵草")
    tier = int(garden_cfg.get("tier") or 1)
    # 0 = 按空地自动算购买数量（2026-12-16）；不能用 `or 6`，会把 0 吞成 6
    _raw_qty = garden_cfg.get("seed_qty")
    seed_qty = 6 if _raw_qty is None else int(_raw_qty)
    seed_buy = garden_cfg.get("seed_buy", True)      # 缺种子回执时是否自动购买
    plant_lands = int(garden_cfg.get("plant_lands") or 0)  # >0：逐块种，本轮最多 N 块
    planted = 0                  # 逐块模式本轮已发种植块数（跨页累计）
    replant_cmd = "一键种植#%s#%d" % (plant, tier)
    replant_checked = False  # 一键种植每轮只读一次回执（4 页同指令，去重）
    for p in range(1, pages + 1):
        # accept 加「空闲」（2026-12-15）：6 块地全空闲时长面板把头部
        # （灵植园等级/土地：x/x）顶出可视区，只剩 ④⑤⑥【空闲】+页脚，
        # 旧四关键词全不命中 → 误判「读不出」，补种/买种子整段跳过。
        blob = _query_reply(cfg, win, scale, "我的灵植园#%d" % p,
                            accept=lambda b: any(k in b for k in
                                ("灵植园等级", "生长中", "已成熟", "土地：", "空闲")),
                            timeout=20, changed=False, attempts=3)
        if not blob:
            steps.append({"step": "page", "page": p, "reply": "读不出"})
            continue
        st = _garden_page_state(blob)
        steps.append({"step": "page", "page": p, "mature": st["mature"],
                      "growing": st["growing"], "idle": st["idle"],
                      "pest": st["pest"],
                      "lands": st["lands"], "cap": st["cap"],
                      "reply": blob[:80]})
        acts = []
        if st["mature"]:
            acts.append("收获")
        if st["pest"]:
            acts.append("除虫")
        # 开垦闸门：园子总共 24 块地，cap>24 必是误读（12:31 曾误发 开垦#7）；
        # 已开垦 < 上限 ≤24 才开下一块；garden.reclaim=false 整个停（用户
        # 2026-11-29 21:47：没钱升级，开垦也是花钱动作）
        if (garden_cfg.get("reclaim", True)
                and st["lands"] is not None and st["cap"] is not None
                and 0 < st["cap"] <= 24 and st["lands"] < st["cap"]):
            acts.append("开垦#%d" % (st["lands"] + 1))
        for cmd in acts:
            if cmd in executed:
                continue
            executed.add(cmd)
            r = _send_plain(cfg, win, scale, cmd, wait=2.0)
            steps.append({"step": "page_exec", "cmd": cmd, "ok": bool(r.get("ok"))})

        # 补种：读回执判断是否缺种子（用户 2026-11-29），缺则去灵植商店买
        # （seed_buy=false 时只记账不花钱）。放在收获之后，收获→补种顺序不乱。
        # 2026-12-15：空闲空地同样触发补种——买了种子的下一轮靠它真正种上；
        # 只在 mature 时补种会让全空地的园子永远不再种（实测 12 月 0 次补种）。
        if st["mature"] or st["idle"]:
            if plant_lands > 0:
                # 逐块模式（2026-12-15 用户：种几块地可配置）：按面板空地序号
                # 发「种植#土地序号#灵植#阶」，本轮累计最多 plant_lands 块；
                # 序号读不出的空地不盲种；缺种子 → 买种子并停本轮剩余种植。
                for no in st["idle_plots"]:
                    if planted >= plant_lands:
                        break
                    cmd = "种植#%d#%s#%d" % (no, plant, tier)
                    if cmd in executed:
                        continue
                    executed.add(cmd)
                    rr = _query_reply(cfg, win, scale, cmd,
                                      accept=_garden_plant_accept,
                                      timeout=15, changed=False)
                    planted += 1  # 回执读不出也计数：指令已发，地可能已种上
                    steps.append({"step": "plant", "cmd": cmd,
                                  "reply": (rr or "读不出")[:120]})
                    if _garden_seed_short(rr, cfg):
                        if seed_buy:
                            _garden_buy_seed(
                                cfg, win, scale, plant, tier,
                                _garden_seed_buy_qty(seed_qty, st, rr, plant_lands, planted),
                                executed, steps)
                        else:
                            steps.append({"step": "seed_buy", "skipped": "seed_buy=false"})
                        planted = plant_lands  # 停本轮剩余种植，下一轮再续
                        break
            elif not replant_checked:
                replant_checked = True
                executed.add(replant_cmd)
                rr = _query_reply(cfg, win, scale, replant_cmd,
                                  accept=_garden_plant_accept,
                                  timeout=15, changed=False)
                steps.append({"step": "replant", "cmd": replant_cmd,
                              "reply": (rr or "读不出")[:120]})
                if _garden_seed_short(rr, cfg):
                    if seed_buy:
                        _garden_buy_seed(
                            cfg, win, scale, plant, tier,
                            _garden_seed_buy_qty(seed_qty, st, rr, plant_lands, planted),
                            executed, steps)
                    else:
                        steps.append({"step": "seed_buy", "skipped": "seed_buy=false"})

    # 2026-12-15 用户：种植完还要发除虫（护理收尾，防 2 小时生长期被虫害卡住）。
    # 灵植 2 小时成熟，与任务 interval_sec=7200 对齐：下一轮到点先收获再补种。
    # 只在实际发出过种植（一键或逐块）后补除虫；本轮已因虫害除过则不重复。
    if (replant_checked or planted) and "除虫" not in executed:
        executed.add("除虫")
        r = _send_plain(cfg, win, scale, "除虫", wait=2.0)
        steps.append({"step": "chuchong_after_plant", "cmd": "除虫",
                      "ok": bool(r.get("ok"))})

    # 3) 每日一次：升级 + 炼丹（garden.land_upgrade / garden.pill 可各自关闭，
    #    用户 2026-11-29 21:47：没钱升级，两个都停）
    dailies = []
    if garden_cfg.get("land_upgrade", True):
        dailies.append(("upgraded", "灵植园升级"))
    if garden_cfg.get("pill", True):
        dailies.append(("pill", "炼丹#破界丹"))
    for key, cmd in dailies:
        if gd.get(key):
            continue
        gd[key] = True
        state.save()
        blob = _query_reply(cfg, win, scale, cmd,
                            accept=lambda b: bool(b), timeout=15, changed=False)
        steps.append({"step": key, "cmd": cmd, "reply": (blob or "读不出")[:120]})

    state.save()
    record(cfg, "garden", steps=steps)
    record_ledger(cfg, "garden", event="care", date=day,
                  actions=[s["step"] for s in steps])
    return {"status": "sent", "steps": steps,
            "why": "灵植园护理：%s" % ("、".join(s["step"] for s in steps) or "无动作")}


def _run_zhenfa_carve(cfg, win, scale, state, task):
    """阵法刻画独立开关（用户 2026-12-06）：控制台启用后查「我的阵法」，把所有
    未刻画的槽位逐个「刻画#N#卦位」；全部刻画完成后自动把本任务开关关掉
    （task_cfg enabled=False），避免一直空发。面板读不出 / 仍有未刻画（缺材料等）
    时不关，下一轮 interval 到点再试。与 zhenfa_upgrade 升级前补刻相互独立。

    2026-12-09 用户：面板第 1 件固定是武器，先刻武器；刻完武器再发一次「我的阵法」，
    游戏这时才会提示其余装备要刻什么卦位，按提示继续刻其他装备。"""
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    name = (task or {}).get("name") or "zhenfa_carve"
    panel_accept = lambda b: "八卦阵法" in b or "已激活" in b or "刻画" in b or "生效" in b
    carve_accept = lambda b: "刻画" in b or "成功" in b or "不足" in b or "缺" in b or "未刻画" in b

    def uncarved(blob):
        return [p for p in parse_zhenfa(blob).get("pieces") or []
                if not p.get("carved", True)
                and isinstance(p.get("slot"), int) and 1 <= p["slot"] <= 10
                and p.get("mark") in ZHENFA_MARKS]

    def hinted(blob):
        """回执里游戏直接给出的补刻指令（刻画#N#X），用于武器刻完后的其他装备。"""
        out = []
        for slot, mark in re.findall(
                r"刻画#(\d{1,2})#(%s)" % _ZHENFA_MARK_RE, (blob or "").replace(" ", "")):
            slot = int(slot)
            if 1 <= slot <= 10:
                out.append({"slot": slot, "mark": mark})
        return out

    def pending(blob):
        """待刻清单：按槽位排序；「缺口」段游戏给的目标卦位最权威，覆盖面板同名槽位。"""
        todo = {}
        for p in uncarved(blob):
            if p.get("mark") in ZHENFA_MARKS:
                todo[p["slot"]] = {"slot": p["slot"], "mark": p["mark"], "name": p.get("name")}
        for p in parse_zhenfa_gaps(blob):
            todo[p["slot"]] = dict(todo.get(p["slot"]) or {}, **p)
        for p in hinted(blob):
            todo[p["slot"]] = dict(todo.get(p["slot"]) or {}, **p)
        return [todo[s] for s in sorted(todo)]

    items = []

    def carve_one(p):
        cmd = "刻画#%d#%s" % (p["slot"], p["mark"])
        reply = _query_reply(cfg, win, scale, cmd, accept=carve_accept,
                             timeout=20, changed=False)
        # 2026-12-13 用户：缺材料时游戏会直接回缺什么，记下来别当成功。
        short = bool(re.search(r"不足|缺少|缺材料|不够|无法", reply or ""))
        items.append({"slot": p["slot"], "mark": p["mark"], "name": p.get("name"),
                      "reply": (reply or "")[:160], "ok": bool(reply) and not short,
                      "why": "缺材料" if short else None})

    panel = _query_reply(cfg, win, scale, "我的阵法", accept=panel_accept,
                         timeout=20, changed=False)
    pieces = parse_zhenfa(panel).get("pieces") or []
    if not pieces and not parse_zhenfa_gaps(panel):
        # 面板读不出绝不关开关：防止 OCR 抖动把「还没刻完」误判成「全部刻完」。
        return {"status": "failed", "why": "我的阵法面板读不出，不刻画（防误判自动关闭）"}
    todo = pending(panel)
    if not todo:
        state.set_task_cfg(name, {"enabled": False})
        record_ledger(cfg, "zhenfa", event="carve", action="auto_disable",
                      why="全部已刻画", panel=(panel or "")[:160])
        return {"status": "skipped", "why": "全部已刻画，已自动关闭刻画开关"}
    weapon = next((p for p in todo if p["slot"] == 1), None)
    if weapon is not None:
        carve_one(weapon)
        # 武器刻完重查面板：其余装备的卦位提示此时才出现。
        panel = _query_reply(cfg, win, scale, "我的阵法", accept=panel_accept,
                             timeout=20, changed=False)
        if parse_zhenfa(panel).get("pieces"):
            rest = [p for p in pending(panel) if p["slot"] != 1]
        else:
            rest = [p for p in todo if p["slot"] != 1]
    else:
        rest = todo
    for p in rest:
        carve_one(p)
    # 复查询确认是否刻画完成：完成才关开关；缺材料等没完成就下一轮 interval 继续。
    panel2 = _query_reply(cfg, win, scale, "我的阵法", accept=panel_accept,
                          timeout=20, changed=False)
    done = bool(parse_zhenfa(panel2).get("pieces")) and not pending(panel2)
    if done:
        state.set_task_cfg(name, {"enabled": False})
    record_ledger(cfg, "zhenfa", event="carve", items=items, auto_disabled=done,
                  panel=(panel or "")[:160])
    return {"status": "sent", "items": items, "auto_disabled": done,
            "why": "刻画完成，已自动关闭开关" if done else "仍有未刻画，下一轮继续"}


# ---- 万灵驯骑 / 墟域探索（routine: wanling，2026-12-08）----
# 指令查询（坐骑）：
#   万灵驯骑 = 消耗【万灵旗】开启一轮墟域探索（10 次搜寻）；自开启起 12 小时有效，
#              次数用完或超时需再次消耗万灵旗。
#   墟域搜寻 = 在已开启的探索轮次中搜寻；可能发现灵兽踪迹/神骑异象/坐骑喜好物。
# 设计：万灵旗是消耗品，不能像世界boss 那样无脑定时刷。默认每天最多开 1 轮
# （max_rounds_per_day，可配）。2026-12-08 实测「墟域搜寻半小时一次」：每次 tick
# 只搜寻一次，成功后按 search_cd_sec 重排下一次；一轮 10 次约 5 小时搜完（12h 内有效）。
# 回执措辞官方未给全，解析走保守路线 + 硬上限，宁可少发也不空耗万灵旗。
WANLING_OPEN_CMD = "万灵驯骑"
WANLING_SEARCH_CMD = "墟域搜寻"
# 开启回执里的失败关键词：旗子不够就别反复尝试，当天停机记台账。
RE_WANLING_NOFLAG = re.compile(r"万灵旗.*(不足|不够|没有|缺少)|(?:不足|不够|没有|缺少).*万灵旗")
# 搜寻回执里表示「本轮已结束/未开启」的关键词。
RE_WANLING_ROUND_END = re.compile(
    r"未开启|请先.{0,6}万灵驯骑|没有进行中的探索|次数.{0,4}用完|搜寻.{0,4}用完|已结束|已超时|超过.{0,4}12")
# 搜寻回执里的剩余次数（若印）：「本次探索剩余 X 次」「还剩 X 次」等。
RE_WANLING_LEFT = re.compile(r"(?:剩余|还剩|剩下|余下)\s*(\d{1,2})\s*次")
# 搜寻冷却（2026-12-08 实测）：「❌墟域搜寻冷却中，剩余13分36秒，墟域搜寻半小时一次」。
# 冷却回执不算一次搜寻，不得计入本轮已搜次数，也不走后续交互。
RE_WANLING_SEARCH_CD = re.compile(r"墟域搜寻.{0,4}冷却中|搜寻冷却中")
RE_WANLING_CD_LEFT = re.compile(r"剩余\s*(?:(\d{1,3})\s*分)?\s*(?:(\d{1,2})\s*秒)?")
# 战斗识别（2026-12-13 用户真实回执）：神骑「❤️生命：5,000,000/5,000,000
# 请发送【驯骑#a/q/w/e】与神骑战斗」，驯服失败「进入狂暴状态，可继续投喂或战斗」。
RE_WANLING_BATTLE = re.compile(
    r"生命(?:值)?\s*[：:]|气血\s*[\d,，]|战斗中|进入狂暴|可继续投喂或战斗|"
    r"驯骑#a|与神骑战斗|敌方|攻击你|请使用技能")
RE_WANLING_HP = re.compile(
    r"(?:生命(?:值)?|气血)\s*[：:]?\s*([\d,，]+)\s*/\s*([\d,，]+)")

# ---- 墟域探索实测交互（用户 2026-12-08 提供真实回执）----
# 搜寻后不是直接出结果，而是多步交互：
#   ①「循迹而行」：给三条路线（东/南/西 + 描述），要回方向 → 用户要求「方向随机」。
#   ② 线索追踪：「是否追踪?发送【追踪灵兽】继续，或【放弃踪迹】」「发送【追踪神骑】」，
#      必须回追踪指令，否则线索挂着，后续搜寻只回「当前有未完成的驯骑线索」空耗次数
#      （2026-12-12 用户报「墟域搜寻后没有追踪神兽或灵兽」）。
#   ③ 发现灵兽：「【山海龙鲤】对【灵草】很感兴趣！认可度+15 当前认可度 50/100」，
#      反复投喂提认可度，到阈值后印「已满足投喂驯服条件，可使用驯灵符签订骑契」。
#   ④ 驯服：发「使用 驯灵符」签订骑契；没有驯灵符就先查背包、不够去金币商店买。
RE_WANLING_TRACE = re.compile(r"循迹而行|请发送[：:].{0,12}东|追踪路线")
# 是否追踪 / 未完成线索（线索挂住时搜寻会被拒绝）：两种措辞都要回追踪指令。
RE_WANLING_TRACK = re.compile(r"是否追踪|未完成的驯骑线索|放弃踪迹|发送[【\[]?追踪")
# 追踪指令：优先取回执里明确给出的【追踪X】，读不到再按灵兽/神骑推断或沿用上次。
RE_WANLING_TRACK_CMD = re.compile(
    r"[【\[]\s*(追踪\s*[^\s【】\[\]，,。!！?？]{1,4})\s*[】\]]|发送\s*(追踪\s*[^\s，,。!！?？]{1,4})")
RE_WANLING_DIRS = ("东", "南", "西")  # 循迹方向池，随机选
RE_WANLING_BEAST = re.compile(r"对[【\[]?.{1,8}?[】\]]?很感兴趣|认可度|灵兽|神骑")
# 「生命降至20%以下后可使用驯灵符」只是规则说明，不代表现在可驯服；
# 必须等血量解析达标，或回执明确印「已满足投喂驯服条件/签订骑契」。
RE_WANLING_CAN_TAME = re.compile(r"已满足投喂驯服条件|签订骑契")
RE_WANLING_APPROVAL = re.compile(r"认可度[：:\s]*(\d{1,3})\s*/\s*(\d{1,3})")
# 投喂对象：「对【灵草】很感兴趣」→ 投喂物名称。
RE_WANLING_FEED_ITEM = re.compile(r"对[【\[]([^】\]]{1,8})[】\]]很感兴趣")
RE_WANLING_TAME_OK = re.compile(r"签订骑契|驯服成功|获得坐骑|收服|骑契成功|已收入")
RE_WANLING_TAME_FAILED = re.compile(r"驯服失败|未能压制|进入狂暴状态")
RE_WANLING_NO_TALISMAN = re.compile(r"驯灵符.*(不足|没有|缺少|需要)|(?:不足|没有|缺少|需要).*驯灵符")
# 投喂回执「没有草/草不足」：用户 2026-12-08「背包有草就可以投喂，不用买」。
# 没草就暂停本轮记台账，不自动买草、不盲目空发投喂。
RE_WANLING_NO_FEED = re.compile(
    r"(没有|不足|缺少|暂无).{0,6}(凡草|灵草|仙草|喜好物|该物品|材料)|没有可投喂的物品")


def _wanling_sec(cfg):
    sec = getattr(cfg, "wanling", None) or cfg.raw.get("wanling") or {}
    return sec


def _wanling_cd_seconds(blob):
    """搜寻冷却回执 → 剩余秒数；读不出返回 None（调用方退到 60s 短轮询，同西行）。"""
    s = ocr.normalize(blob or "")
    m = RE_WANLING_CD_LEFT.search(s)
    if not m:
        return None
    mm, ss = m.group(1), m.group(2)
    if mm is None and ss is None:
        return None
    return int(mm or 0) * 60 + int(ss or 0)


def _wanling_bag_count(blob):
    """「背包 驯灵符」回执 → 持有数。括号/ xN / 没有=0；读不出返回 None（必须停手，不猜）。"""
    s = ocr.normalize(blob or "")
    if not s:
        return None
    if any(k in s for k in ("没有", "暂无", "未找到", "背包为空", "无物品")) and "驯灵符" in s:
        return 0
    m = re.search(r"驯灵符[】\]\s]*[(（x×*]\s*(\d{1,4})", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,4})\s*个?驯灵符", s)
    if m:
        return int(m.group(1))
    return None


def _wanling_hp(blob):
    """战斗回执 → (当前生命, 最大生命)；支持千分位逗号，读不出返回 None。"""
    m = RE_WANLING_HP.search(ocr.normalize(blob or ""))
    if not m:
        return None
    try:
        cur = int(m.group(1).replace(",", "").replace("，", ""))
        maximum = int(m.group(2).replace(",", "").replace("，", ""))
    except (TypeError, ValueError):
        return None
    return (cur, maximum) if maximum > 0 else None


def _wanling_track_cmd(norm, sec, data=None):
    """追踪回执 → 追踪指令（追踪灵兽/追踪神骑/追踪神兽）。
    优先用回执里印的【追踪X】；读不到按灵兽/神骑关键词取配置兜底；再退到上次记下的指令。"""
    m = RE_WANLING_TRACK_CMD.search(norm or "")
    if m:
        return (m.group(1) or m.group(2) or "").replace(" ", "")
    if data and data.get("pending_track"):
        return str(data["pending_track"])
    if "神骑" in (norm or "") or "神兽" in (norm or ""):
        return str(sec.get("track_shenqi_cmd") or "追踪神骑")
    if "灵兽" in (norm or ""):
        return str(sec.get("track_ling_cmd") or "追踪灵兽")
    return None


def _purchase_reply_gold(blob):
    """购买回执 → 实际消耗金币；支持万/亿，读不出返回 None。"""
    s = ocr.normalize(blob or "")
    m = re.search(
        r"(?:消耗|扣除|花费)(?:金币)?\s*[:：]?\s*\D{0,2}([\d,，]+)\s*(万|亿)?", s)
    if not m:
        return None
    digits = m.group(1).replace(",", "").replace("，", "")
    if not digits.isdigit():
        return None
    return int(digits) * {"万": 10000, "亿": 100000000}.get(m.group(2), 1)


def _wanling_tame(cfg, win, scale, sec):
    """满足驯服条件后：查背包驯灵符 → 没有就按 buy_cmd 买 → 发「使用 驯灵符」。
    返回 (outcome, note)：next=本次搜寻收尾 / pause=缺料或没配指令停手 / retry=读不出。"""
    bag_cmd = str(sec.get("bag_cmd") or "背包 驯灵符")
    use_cmd = str(sec.get("use_cmd") or "使用 驯灵符")
    buy_cmd = str(sec.get("buy_cmd") or "")
    blob = _query_reply(cfg, win, scale, bag_cmd,
                        accept=lambda b: ("驯灵符" in b or "背包" in b or "暂无" in b or "没有" in b),
                        timeout=12, changed=False)
    have = _wanling_bag_count(blob)
    record_ledger(cfg, "wanling", event="bag", have=have, reply=(blob or "")[:200])
    if have is None:
        return ("retry", "背包驯灵符数量读不出，停手")
    if have <= 0:
        if not buy_cmd:
            return ("pause", "没有驯灵符，且未配置 buy_cmd（金币商店购买指令），停手等你补")
        bb = _query_reply(cfg, win, scale, buy_cmd,
                          accept=lambda b: ("驯灵符" in b or "购买" in b or "金币" in b or "获得" in b),
                          timeout=15, changed=False)
        bn = ocr.normalize(bb or "")
        record_ledger(cfg, "wanling", event="buy", reply=(bb or "")[:200])
        if any(k in bn for k in ("金币不足", "购买失败", "无法购买", "不够")):
            return ("pause", "购买驯灵符失败（%s）" % bn[:30])
        if bb:
            # 价格不固定时以购买回执的实际消耗为准。
            record_ledger(cfg, "goldshop", event="buy", item="驯灵符", qty=1,
                          gold=_purchase_reply_gold(bb), cmd=buy_cmd)
    blob2 = _query_reply(cfg, win, scale, use_cmd,
                         accept=lambda b: ("驯灵符" in b or "骑契" in b or "驯服" in b or "坐骑" in b or "收服" in b),
                         timeout=15, changed=False)
    n2 = ocr.normalize(blob2 or "")
    record_ledger(cfg, "wanling", event="tame", reply=(blob2 or "")[:200])
    if RE_WANLING_NO_TALISMAN.search(n2):
        return ("pause", "驯灵符仍不足，无法签订骑契")
    if RE_WANLING_TAME_FAILED.search(n2):
        # 2026-12-13 用户：驯服失败进入狂暴，不能把本次搜寻收尾等半小时；
        # 把完整回执交回交互循环，接着发驯骑技能，途中仍可投喂。
        return ("battle", n2)
    return ("next", "已发使用驯灵符（%s）" % (n2[:30] or "驯服流程走完"))


def _wanling_interact(cfg, win, scale, sec, blob, budget, data=None):
    """驱动一次搜寻后的多步交互，直到本次搜寻可收尾。

    2026-12-13 用户规则：灵兽/神骑进入战斗后依次发「驯骑#a/q/w/e」，
    生命降到阈值（默认 20%）就用初阶驯灵符；驯服失败进入狂暴也继续打。
    灵兽按回执喜好投喂仙草/灵草/凡草；神骑/神兽不投喂，直接发技能。
    返回 (outcome, note)：next=继续下一次搜寻 / round_end=本轮结束 /
    pause=缺料或超步数停手 / retry=回执读不出。
    """
    import random
    feed_cmd = str(sec.get("feed_cmd") or "")
    dirs = tuple(sec.get("directions") or WANLING_DIRS_DEFAULT)
    skills = tuple(sec.get("battle_skills") or ("驯骑#a", "驯骑#q", "驯骑#w", "驯骑#e"))
    battle_cap = int(sec.get("battle_cap") or 40)
    capture_pct = float(sec.get("capture_hp_pct") or 20) / 100.0
    step = 0
    skill_i = 0
    norm = ocr.normalize(blob or "")
    while step < budget:
        step += 1
        if not norm:
            return ("retry", "搜寻回执读不出")
        if RE_WANLING_ROUND_END.search(norm):
            return ("round_end", norm[:40])
        # 2026-12-13 用户：灵兽才投喂；神骑/神兽始终直接发驯骑技能。
        # pending_track / battle_divine 记住种类，避免后续技能回执不再印「神骑」时误判。
        divine = bool(re.search(r"神骑|神兽", norm) or (data and (
            data.get("battle_divine") or data.get("pending_track") in ("追踪神骑", "追踪神兽"))))
        if divine and data is not None:
            data["battle_divine"] = True
        # 是否追踪 / 未完成线索：必须回追踪指令，否则线索挂住、后续搜寻被拒。
        if RE_WANLING_TRACK.search(norm):
            cmd = _wanling_track_cmd(norm, sec, data)
            if not cmd:
                return ("pause", "回执要求追踪线索，但读不出追踪指令，停手等你确认")
            blob = _query_reply(cfg, win, scale, cmd,
                                accept=lambda b: any(k in b for k in (
                                    "追踪", "灵兽", "神骑", "踪迹", "异象", "认可度", "很感兴趣",
                                    "驯服", "骑契", "获得", "生命", "气血", "驯骑", "战斗",
                                    "狂暴", "失败", "放弃")),
                                timeout=12, changed=False)
            record_ledger(cfg, "wanling", event="track", cmd=cmd, reply=(blob or "")[:200])
            if data is not None:
                data["pending_track"] = cmd
                data["battle_divine"] = bool("神骑" in cmd or "神兽" in cmd)
                data["feed_item"] = None
            norm = ocr.normalize(blob or "")
            continue
        # 明确已满足投喂驯服条件 → 查背包/买/用驯灵符；失败则把回执交回战斗分支。
        if RE_WANLING_CAN_TAME.search(norm):
            outcome, info = _wanling_tame(cfg, win, scale, sec)
            if outcome == "battle":
                norm = info
                budget = max(budget, battle_cap)
                continue
            return outcome, info
        # 循迹而行 / 踪迹扑朔：随机选东/南/西。
        if RE_WANLING_TRACE.search(norm):
            d = random.choice(dirs)
            blob = _query_reply(cfg, win, scale, d,
                                accept=lambda b: any(k in b for k in (
                                    "循迹", "追踪路线", "灵兽", "神骑", "踪迹", "异象", "认可度",
                                    "很感兴趣", "获得", "搜寻", "生命", "驯骑", "战斗", "狂暴")),
                                timeout=12, changed=False)
            record_ledger(cfg, "wanling", event="trace", dir=d, reply=(blob or "")[:200])
            norm = ocr.normalize(blob or "")
            continue
        # 投喂回执「没有草/草不足」→ 没草就暂停本轮，不自动买草、不空发投喂。
        if RE_WANLING_NO_FEED.search(norm):
            return ("pause", "背包没有草（凡草/灵草/仙草），无法投喂，本轮暂停（按你要求不自动买草）")
        # 灵兽出现喜好物/认可度提示：按回执的仙草/灵草/凡草投喂；
        # 神骑/神兽不投喂，即使回执带认可度也直接落到战斗分支。
        appr = RE_WANLING_APPROVAL.search(norm)
        needs_feed = bool(RE_WANLING_FEED_ITEM.search(norm)) or (
            appr is not None and int(appr.group(1)) < int(appr.group(2)))
        if needs_feed and not divine:
            mitem = RE_WANLING_FEED_ITEM.search(norm)
            if mitem and data is not None:
                data["feed_item"] = mitem.group(1)
            item = (mitem.group(1) if mitem else
                    (data or {}).get("feed_item") or "凡草")
            if not feed_cmd:
                return ("pause", "发现灵兽需投喂【%s】，但未配置 feed_cmd（投喂指令），停手等你补" % item)
            cmd = feed_cmd.replace("{item}", item)
            blob = _query_reply(cfg, win, scale, cmd,
                                accept=lambda b: any(k in b for k in (
                                    "认可度", "很感兴趣", "驯服", "骑契", "获得", "灵兽", "神骑",
                                    "生命", "驯骑", "战斗", "狂暴", "没有", "不足", "草")),
                                timeout=12, changed=False)
            record_ledger(cfg, "wanling", event="feed", item=item, reply=(blob or "")[:200])
            norm = ocr.normalize(blob or "")
            continue
        # 生命降至阈值（默认 20%）→ 使用初阶驯灵符；失败继续战斗，不结束搜寻。
        hp = _wanling_hp(norm)
        if hp is not None and hp[0] > 0 and hp[0] <= hp[1] * capture_pct:
            outcome, info = _wanling_tame(cfg, win, scale, sec)
            if outcome == "battle":
                norm = info
                budget = max(budget, battle_cap)
                continue
            return outcome, info
        if RE_WANLING_BATTLE.search(norm):
            if hp is not None and hp[0] <= 0:
                return ("pause", "灵兽生命已归零，停止技能，等待你确认")
            budget = max(budget, battle_cap)
            cmd = skills[skill_i % len(skills)]
            skill_i += 1
            blob = _query_reply(cfg, win, scale, cmd,
                                accept=lambda b: any(k in b for k in (
                                    "生命", "气血", "驯骑", "战斗", "狂暴", "投喂", "认可度",
                                    "很感兴趣", "驯服", "骑契", "获得", "灵兽", "神骑",
                                    "不足", "失败", "没有", "草")),
                                timeout=12, changed=False)
            record_ledger(cfg, "wanling", event="battle", cmd=cmd, hp=hp,
                          reply=(blob or "")[:200])
            norm = ocr.normalize(blob or "")
            continue
        # 普通发现（灵兽踪迹/神骑异象等，无需交互）→ 本次搜寻收尾。
        return ("next", norm[:40])
    return ("pause", "单次搜寻交互步数超预算（%d 步），停手防死循环" % budget)


WANLING_DIRS_DEFAULT = ("东", "南", "西")


def _run_wanling(cfg, win, scale, state, task=None):
    """万灵驯骑 → 墟域搜寻 自动探索。每次 tick 推进当前轮次。"""
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    # 上一轮搜寻冷却写的 tasks[name].next_fire_at 把本轮放行了：进来先消费掉，
    # 避免残留影响后续调度（due 只读不删，同西行）。
    tname = (task or {}).get("name")
    if tname:
        state.data.setdefault("tasks", {}).setdefault(tname, {}).pop("next_fire_at", None)
    sec = _wanling_sec(cfg)
    open_cmd = str(sec.get("open_cmd") or WANLING_OPEN_CMD)
    search_cmd = str(sec.get("search_cmd") or WANLING_SEARCH_CMD)
    per_round = int(sec.get("per_round") or 10)
    max_rounds = int(sec.get("max_rounds_per_day") or 1)
    search_cap = int(sec.get("search_cap") or (per_round + 2))  # 单次搜寻的交互步数硬上限，防死循环
    search_cd_sec = float(sec.get("search_cd_sec") or 1800)  # 搜寻冷却：游戏固定半小时
    ttl_sec = float(sec.get("round_ttl_sec") or 12 * 3600)

    day = time.strftime("%Y-%m-%d")
    data = state.data.setdefault("wanling", {})
    if data.get("day") != day:
        data.update(day=day, rounds=0, active=False, opened_at=0, searched=0, halt=None,
                    pending_track=None, battle_divine=False, feed_item=None)
        state.save()
    if data.get("halt"):
        return {"status": "skipped", "why": "今日万灵探索已停：%s" % data["halt"]}

    now = time.time()
    # 进行中的轮次若已超 12 小时，按超时作废，需重新开启。
    if data.get("active") and now - float(data.get("opened_at") or 0) > ttl_sec:
        data.update(active=False, searched=0, pending_track=None,
                    battle_divine=False, feed_item=None)
        state.save()
        record_ledger(cfg, "wanling", event="round_timeout")

    # 1) 没有进行中的轮次 → 视当日开启额度决定是否开新轮。
    if not data.get("active"):
        if int(data.get("rounds") or 0) >= max_rounds:
            return {"status": "skipped",
                    "why": "今日已开 %d/%d 轮，达上限（耗万灵旗，不多开）" % (data["rounds"], max_rounds)}
        blob = _query_reply(cfg, win, scale, open_cmd,
                            accept=lambda b: ("万灵" in b or "墟域" in b or "搜寻" in b
                                              or "探索" in b or "不足" in b or "坐骑" in b),
                            timeout=15, changed=False)
        norm = ocr.normalize(blob or "")
        if RE_WANLING_NOFLAG.search(norm):
            data["halt"] = "万灵旗不足"
            state.save()
            record_ledger(cfg, "wanling", event="open_fail", why="万灵旗不足", reply=(blob or "")[:200])
            return {"status": "halted", "why": "万灵旗不足，今日探索停止", "reply": (blob or "")[:160]}
        # 「已开启/进行中/请先完成当前」= 之前已开过（重启/手动），直接接着搜寻，不重复耗旗。
        already = bool(re.search(r"进行中|已开启|请先完成|已有.{0,4}探索", norm))
        if not already and not norm:
            record_ledger(cfg, "wanling", event="open_unread", reply=(blob or "")[:200])
            return {"status": "retry", "why": "万灵驯骑回执读不出，下一轮再试（不重复发，避免误耗旗）"}
        data.update(active=True, opened_at=now, searched=0)
        if not already:
            data["rounds"] = int(data.get("rounds") or 0) + 1
        state.save()
        record_ledger(cfg, "wanling", event="open", already=already,
                      rounds=data["rounds"], reply=(blob or "")[:200])

    # 2) 当前轮次每次 tick 只搜寻一次（2026-12-08 实测：墟域搜寻半小时一次，
    #    连发只会吃冷却回执）。成功后按 search_cd_sec 写 next_fire_at 重排下一次，
    #    到点由 safety.due 放行；每次搜寻可能是多步交互（循迹选方向→投喂→驯服）。
    searched = int(data.get("searched") or 0)
    if _stopped():
        return {"status": "skipped", "searched": searched, "why": "已停止"}
    blob = _query_reply(cfg, win, scale, search_cmd,
                        accept=lambda b: ("墟域" in b or "搜寻" in b or "灵兽" in b or "神骑" in b
                                          or "踪迹" in b or "异象" in b or "喜好" in b or "获得" in b
                                          or "万灵" in b or "探索" in b or "循迹" in b or "认可度" in b
                                          or "冷却" in b or "追踪" in b or "放弃" in b
                                          or "生命" in b or "气血" in b or "驯骑" in b
                                          or "战斗" in b or "狂暴" in b or "驯服" in b),
                        timeout=12, changed=False)
    last_reply = (blob or "")[:200]
    record_ledger(cfg, "wanling", event="search", n=searched + 1, reply=last_reply)

    # 冷却回执：不计入已搜次数、不走交互，按游戏报的剩余时间到点重试。
    norm = ocr.normalize(blob or "")
    if RE_WANLING_SEARCH_CD.search(norm):
        cd = _wanling_cd_seconds(norm)
        wait = cd + 10 if cd else 60  # 读不出剩余秒数退到 60s 轮询，尽快抓空窗（同西行）
        if tname:
            state.data.setdefault("tasks", {}).setdefault(tname, {})["next_fire_at"] = time.time() + wait
        state.save()
        record_ledger(cfg, "wanling", event="search_cd", cd=cd, wait=wait, reply=last_reply)
        return {"status": "skipped", "searched": searched,
                "why": "墟域搜寻冷却中（%s），%ds 后重试" % (("%ds" % cd) if cd else "剩余读不出", wait)}

    # 驱动本次搜寻的后续交互（追踪线索/选方向/投喂/驯服），直到可收尾或需停手。
    outcome, info = _wanling_interact(cfg, win, scale, sec, blob, budget=search_cap, data=data)
    record_ledger(cfg, "wanling", event="interact", outcome=outcome, info=info[:200])

    if outcome == "next":
        searched += 1
        data["searched"] = searched
        # 本次搜寻交互走完，线索已追完/收尾 → 清掉待追踪指令，避免下轮误追旧线索。
        data["pending_track"] = None
        data["battle_divine"] = False
        data["feed_item"] = None
        if searched >= per_round:
            # 跑满 per_round：本轮完成。
            data.update(active=False, searched=0)
            state.save()
            record_ledger(cfg, "wanling", event="round_done", searched=searched)
            return {"status": "done", "searched": searched, "why": "本轮搜寻完成"}
        wait = search_cd_sec + 10
        if tname:
            state.data.setdefault("tasks", {}).setdefault(tname, {})["next_fire_at"] = time.time() + wait
        state.save()
        record_ledger(cfg, "wanling", event="search_ok", searched=searched,
                      per_round=per_round, wait=wait)
        return {"status": "sent", "searched": searched,
                "why": "本次搜寻完成（%d/%d），%ds 后下一次" % (searched, per_round, wait)}
    if outcome == "round_end":
        data.update(active=False, searched=0, pending_track=None,
                    battle_divine=False, feed_item=None)
        state.save()
        record_ledger(cfg, "wanling", event="round_end", why=info[:60])
        return {"status": "done", "searched": searched,
                "why": "本轮墟域探索结束（%s）" % info[:40]}
    # battle / pause / retry：保留 active 与 searched，下一轮 tick 续，不重头开（不重复耗旗）。
    state.save()
    status = "retry" if outcome == "retry" else "paused"
    return {"status": status, "searched": searched, "why": info}


def _run_routine(cfg, win, scale, kind, state=None, task=None):
    """免费日常流水线：全部纯金币/免费指令，按 kind 编排步骤。"""
    if kind == "garden":
        return _run_garden(cfg, win, scale, state, task)
    if kind == "wanling":
        return _run_wanling(cfg, win, scale, state, task)
    if kind in ("dungeon", "dungeon_close"):
        # 双修↔副本 状态机（用户 2026-11-23）：两个 routine 共用同一套判定，
        # 谁先到谁推进状态；未满足条件时 skipped，下一 tick 再查。
        return _run_dual_dungeon(cfg, win, scale, state)
    if kind == "progress":
        # 打怪 8 次 / 合欢魔主 5 次进度探测（用户 2026-11-25）：半小时一次，
        # 发「状态」读游戏回执的「今日打怪 X/8」等，写 .wxmacro/progress.jsonl；
        # 读不出用本地发送计数兜底，记满即标记当日 fulfilled，之后静默跳过。
        if state is None:
            return {"status": "failed", "why": "缺状态"}
        day = time.strftime("%Y-%m-%d")
        daguai_cap = _dd_daily_cap(cfg, "daguai") or 8
        hehuan_cap = _hehuan_cap(cfg) or 5
        prev = state.data.get("progress_day") or {}
        if prev.get("date") == day and prev.get("fulfilled"):
            return {"status": "skipped", "why": "今日打怪/合欢台账已记满，等明日重置"}
        blob = _query_reply(cfg, win, scale, "状态",
                            accept=lambda b: "打怪" in b or "状态" in b or "血量" in b or "合欢" in b,
                            timeout=20, changed=False)
        parsed = parse_daily_progress(blob)
        game_progress = _note_daguai_game_progress(state, blob)
        daguai_n = parsed.get("daguai", state.task_sent_today("daguai"))
        hehuan_n = parsed.get("hehuan", _hehuan_summons(state, day))
        full = daguai_n >= daguai_cap and hehuan_n >= hehuan_cap
        if full:
            state.data["progress_day"] = {"date": day, "fulfilled": True, "at": time.time()}
        if full or game_progress:
            state.save()
        record_ledger(cfg, "progress", event="check", date=day,
                      daguai=daguai_n, daguai_cap=daguai_cap,
                      hehuan=hehuan_n, hehuan_cap=hehuan_cap,
                      full=full, source="game" if parsed else "local", blob=(blob or "")[:200])
        return {"status": "sent", "daguai": daguai_n, "daguai_cap": daguai_cap,
                "hehuan": hehuan_n, "hehuan_cap": hehuan_cap, "full": full,
                "why": "进度已记满" if full else "进度台账已更新"}
    if kind == "hehuan":
        # 2026-11-26 用户：回执「⚠️你已有合欢魔主，请先完成当前战斗！」/ boss 面板仍在
        # → 不重新召唤，直接开打；只有真·召唤失败才跳过。
        # 另外「今日召唤次数」只数真实召唤成功，查面板/补打不占额度（旧实现拿
        # task_sent_today 计，4 次空转就把 5 次额度烧完，boss 反而没人打）。
        # 2026-12-01 用户：打到一半收到「当前没有你召唤的合欢魔主 / BOSS已超时消散」
        # → 立刻停技能、当场重新召唤接着打（旧实现记成 kill 后返回，空等下一轮
        # 30 分钟）。重召仍占每日 cap 次额度，次数用尽走 hehuan_halt 不再召。
        # 2026-12-01 二次修复：游戏一直回「当前没有你召唤的…发送【合欢魔主】召唤」
        # 说明召唤根本没生效（多为游戏侧当天次数已用完）。gone 不计真实召唤数，
        # cap 闸门拦不住 → 每半小时刷一轮（一轮最多 7 条）。改为：
        #   1) 每轮任务内最多重召 1 次（不再 cap+2 连发）；
        #   2) gone 按天计数，累计 >= GONE_BUDGET 当天直接静默，不再每半小时试；
        #      一旦 alive（真召唤出 boss/面板在）立即清零，不影响正常日。
        if state is None:
            return {"status": "failed", "why": "缺状态"}
        today = time.strftime("%Y-%m-%d")
        cap = _hehuan_cap(cfg)
        GONE_BUDGET = 3  # 当天允许的空回执（没有你召唤/已消散）次数

        def gone_streak():
            g = state.data.get("hehuan_gone") or {}
            return int(g.get("n") or 0) if g.get("date") == today else 0

        def settle(killed, why=None, **extra):
            """收尾记账：打死清标记，还活着挂标记让下一轮继续补打。"""
            if killed:
                state.data.pop("hehuan_boss_alive", None)
            else:
                state.data["hehuan_boss_alive"] = today
            state.save()
            record_ledger(cfg, "hehuan", event="kill" if killed else "pending",
                          date=today, summons=_hehuan_summons(state, today),
                          cap=cap, why=why, **extra)

        def gone(reply):
            """boss 已不在：核对本地计数，满额当天停；未满才允许当场重召（每号独立，不查共享台账）。"""
            state.data.pop("hehuan_boss_alive", None)
            state.data["hehuan_gone"] = {"date": today, "n": gone_streak() + 1}
            have = _hehuan_summons(state, today)
            exhausted = have >= cap
            if exhausted:
                state.data["hehuan_halt"] = today
            state.save()
            record_ledger(cfg, "hehuan", event="gone", date=today,
                          summons=have, cap=cap, exhausted=exhausted,
                          gone_n=gone_streak(), gone_budget=GONE_BUDGET,
                          why="boss 已不在：%s" % (reply or "")[:40])
            if exhausted:
                _sync_counter(cfg, state, name="hehuan_mozhu")
            return exhausted, have

        def mark_exhausted(source, reply=""):
            """游戏已确认满额：校准本地计数到 cap、回写并当天停发（每号独立，不查共享台账）。"""
            have = max(cap, _hehuan_summons(state, today))
            state.data["hehuan_day"] = {"date": today, "summons": have}
            state.data["hehuan_halt"] = today
            # 2026-12-08 用户：台账已 5/5 却还在每半小时发「合欢魔主」撞「已用尽」。
            # 次数用尽还能收到这条拒绝，说明当前没有 boss（有 boss 会回 boss 面板/
            # 你已有合欢魔主），旧的待打标记必须清掉，否则 flagged 会绕过 halt 闸门
            # 每轮再发一次召唤。
            state.data.pop("hehuan_boss_alive", None)
            state.save()
            record_ledger(cfg, "hehuan", event="exhausted", date=today,
                          summons=have, cap=cap, source=source,
                          blob=(reply or "")[:200])
            _sync_counter(cfg, state, name="hehuan_mozhu")
            return have

        # 每号独立：召唤次数纯本地 state 计数，不查共享台账（2026-12-06 用户确认）。
        for _round in range(2):  # 首轮 + 当场重召 1 次；不要一轮连发一串
            if gone_streak() >= GONE_BUDGET:
                return {"status": "skipped",
                        "why": "今天已连续 %d 次回「没有你召唤/已消散」，召唤未生效，"
                               "当天停发防刷屏；请检查游戏侧召唤次数，或等明日重置"
                               % gone_streak()}
            flagged = (state.data.get("hehuan_boss_alive") or "") == today
            if flagged and (state.data.get("hehuan_halt") or "") == today:
                # halt 只会在游戏明确「今日次数已用尽」后写入，而那时没有 boss；
                # 待打标记必然已失效，清掉并直接停发，不再每轮撞一次拒绝回执。
                state.data.pop("hehuan_boss_alive", None)
                state.save()
                return {"status": "skipped",
                        "why": "今日召唤次数已用尽且无待打 boss，等明日 0 点重置"}
            if not flagged:
                if (state.data.get("hehuan_halt") or "") == today:
                    have = _hehuan_summons(state, today)
                    if have < cap:
                        # 旧版只写 halt 未校准 summons；升级后首轮自动补账。
                        have = mark_exhausted("legacy_halt")
                        return {"status": "skipped",
                                "why": "今日召唤次数已用尽，已校准 %d/%d，等明日 0 点重置"
                                       % (have, cap)}
                    return {"status": "skipped", "why": "今日召唤次数已用尽，等明日 0 点重置"}
                have = _hehuan_summons(state, today)
                if have >= cap:
                    state.data["hehuan_halt"] = today
                    state.save()
                    return {"status": "skipped", "why": "今日已召唤 %d/%d 次，无待打 boss" % (have, cap)}
            # 2026-12-20 用户（好运气）：「合欢魔主发完立马发合欢技能」。
            # ① 上一轮已挂待打 boss 标记（hehuan_boss_alive）时不再重发「合欢魔主」探测：
            #    游戏会回「你已有合欢魔主，请先完成当前战斗！」刷屏还拖慢出手；直接进
            #    技能循环，boss 真要已消散，技能回执会回「没有你召唤」，照常重召/停手。
            # ② 刚发完「合欢魔主」召唤回执读不出（群里刷屏/OCR 漏识别）不再整轮跳过：
            #    召唤多半已成功，旧逻辑跳过后 boss 白站 30 分钟，下一轮再发「合欢魔主」
            #    就撞「你已有合欢魔主，请先完成当前战斗！」。改为照常立刻发合欢技能，
            #    由技能回执判断 boss 在不在（不在走重召/停手，不盲打空转）。
            pending_count = False   # 召唤回执读不出：等技能战报/探针确认成功再计数
            if not flagged:
                blob = _query_reply(
                    cfg, win, scale, "合欢魔主",
                    accept=lambda b: (_hehuan_boss_alive(b) or _hehuan_summon_succeeded(b)
                                      or any(k in b for k in _HEHUAN_GONE_KEYS + _HEHUAN_REFUSE_KEYS)),
                    timeout=8, attempts=1)
                if not blob:
                    # 2026-12-18 用户（好运气）：额度用尽回执是固定文案，半小时一次完全
                    # 相同，_query_reply 只认「新增块」的去重会把它当成旧块过滤掉 → 整天
                    # 每轮都「召唤回复读不出」、台账一直 0/5、反复空召唤（当天实测 30 轮）。
                    # 读不出时再按「自己这条指令之后」扫一眼屏幕：只要自己这条指令下方就
                    # 是这句用尽回执，就按游戏回执把台账校准到 5 并当天停发。
                    onscreen = ""
                    try:
                        lines = ocr.recognize(capture.crop_ratio(capture.capture(win),
                                                                 cfg.region("messages")))
                        cut = _own_cmd_index(lines, "合欢魔主")
                        if cut is not None:
                            onscreen = "".join(ocr.normalize(l.text) for l in lines[cut + 1:])
                    except Exception:
                        onscreen = ""
                    if any(k in onscreen for k in _HEHUAN_EXHAUSTED_KEYS):
                        have = mark_exhausted("game_reply_onscreen")
                        return {"status": "skipped",
                                "why": "游戏回执今日召唤次数已用尽，已校准 %d/%d，当天停止"
                                       % (have, cap)}
                    pending_count = True
                alive = _hehuan_boss_alive(blob)
                if not alive and any(k in blob for k in _HEHUAN_GONE_KEYS):
                    exhausted, have = gone(blob)
                    if exhausted:
                        return {"status": "skipped",
                                "why": "boss 已不在，今日已召唤 %d/%d 次，当天停止" % (have, cap)}
                    continue  # 未满额才当场重召一次；下一轮开头会检查空回执预算
                if not alive and _hehuan_refused(blob):
                    if any(k in blob for k in ("用尽", "用完", "次数已达", "已达上限", "次数已用完")
                           + _HEHUAN_EXHAUSTED_KEYS):
                        # 游戏明确告知当日额度耗尽：以游戏回执校准本地计数到 cap
                        # 并回写；不能只写 halt，留下旧的 3/5、4/5。
                        have = mark_exhausted("game_reply", blob)
                        return {"status": "skipped",
                                "why": "游戏回执今日召唤次数已用尽，已校准 %d/%d，当天停止"
                                       % (have, cap)}
                    return {"status": "skipped", "why": "召唤失败：%s" % blob[:40]}
                if not alive and not _hehuan_summon_succeeded(blob) and not pending_count:
                    return {"status": "skipped",
                            "why": "未识别为召唤成功，不计次数、不攻击：%s" % blob[:40]}
                if alive:
                    # 游戏面板是权威次数来源；补打本身不加分，但「剩余 r/cap」可补齐
                    # 重启前、手动或其他漏记的召唤。只向上校准，避免 OCR 抖动把次数回退。
                    quota = _hehuan_panel_quota(blob)
                    if quota:
                        used, total = quota
                        if total == cap and used > _hehuan_summons(state, today):
                            state.data["hehuan_day"] = {"date": today, "summons": used}
                if alive or _hehuan_summon_succeeded(blob):
                    # alive / 召唤成功：召唤链路是好的，清空当天的空回执计数
                    state.data["hehuan_gone"] = {"date": today, "n": 0}
                    state.save()
                if alive:
                    record_ledger(cfg, "hehuan", event="resume", date=today,
                                  summons=_hehuan_summons(state, today), cap=cap,
                                  blob=(blob or "")[:200])
                    # 补打轮次也刷一次台账：次数不变，但 updated_at 会动，控制台能看出
                    # 这台在打收尾（不是卡住）
                    _sync_counter(cfg, state, name="hehuan_mozhu")
                elif not pending_count:
                    n = _hehuan_bump(state, today)
                    state.save()
                    record_ledger(cfg, "hehuan", event="summon", date=today,
                                  summons=n, cap=cap, blob=(blob or "")[:200])
                    # 召唤成功立刻入库（技能循环可能要打十几轮，别等整轮结束才计数）
                    _sync_counter(cfg, state, name="hehuan_mozhu")
            else:
                record(cfg, "hehuan_direct_attack",
                       why="待打 boss 标记在，跳过「合欢魔主」直接发合欢技能")

            killed_in = None
            silent = 0
            skipped_cd = []
            resummon = False
            for i in range(10):
                skill_key = "a" if i % 2 == 0 else "q"
                skill = "合欢#%s" % skill_key
                reply = _query_reply(cfg, win, scale, skill, accept=lambda b: True, timeout=15)
                if not reply:
                    silent += 1
                    if silent >= 3:
                        # 连续读不到技能回复（深夜群静 OCR 漏识别 / 播报被刷屏顶出可视区）：
                        # 旧逻辑连续 2 次就停，boss 明明还活着却不打了（2026-12-05 用户：
                        # 「你已有合欢魔主」却不发技能）。改为先插一次「合欢魔主」探针
                        # 确认 boss 还在不在——活着就清零继续打，没了才走重召/收尾，
                        # 与世界boss「读不到回复就转查询重探」一致，不轻易停手。
                        probe = _query_reply(
                            cfg, win, scale, "合欢魔主",
                            accept=lambda b: (_hehuan_boss_alive(b) or
                                              any(k in b for k in _HEHUAN_GONE_KEYS)),
                            timeout=15)
                        if _hehuan_boss_alive(probe):
                            if pending_count:
                                # 召唤回执读不出但探针确认 boss 在场：补记一次真实召唤
                                n = _hehuan_bump(state, today)
                                state.save()
                                record_ledger(cfg, "hehuan", event="summon", date=today,
                                              summons=n, cap=cap, blob=(probe or "")[:200],
                                              source="probe_alive")
                                _sync_counter(cfg, state, name="hehuan_mozhu")
                                pending_count = False
                            silent = 0
                            continue
                        if probe and any(k in probe for k in _HEHUAN_GONE_KEYS):
                            exhausted, have = gone(probe)
                            if exhausted:
                                return {"status": "skipped", "summon_replied": True,
                                        "why": "boss 已不在，今日已召唤 %d/%d 次，当天停止" % (have, cap)}
                            resummon = True
                            break
                        # 探针也读不出：再给一轮机会，silent>=4 才真正停（防刷屏空打）
                        if silent >= 4:
                            settle(False, why="连续读不到攻击回复且探针无回复，停止",
                                   skipped_cd=skipped_cd)
                            return {"status": "sent", "summon_replied": True, "killed_in": None,
                                    "why": "连续读不到攻击回复，停止"}
                    continue
                silent = 0
                if pending_count and _hehuan_summon_succeeded(reply):
                    # 召唤回执读不出，但技能战报带明确「已召唤/召唤成功/boss累计伤害」：
                    # 补记一次真实召唤（不确认的战报不计次，遵守计数铁律）。
                    n = _hehuan_bump(state, today)
                    state.save()
                    record_ledger(cfg, "hehuan", event="summon", date=today,
                                  summons=n, cap=cap, blob=(reply or "")[:200],
                                  source="skill_reply")
                    _sync_counter(cfg, state, name="hehuan_mozhu")
                    pending_count = False
                if any(k in reply for k in ("结算", "击杀", "奖励", "掉落", "结束")):
                    killed_in = i + 1
                    settle(True, killed_in=killed_in, skipped_cd=skipped_cd)
                    break
                if "没有你召唤" in reply or "消散" in reply:
                    # 停技能并核对本地计数：满额直接收工，未满才跳出攻击循环当场重召。
                    exhausted, have = gone(reply)
                    if exhausted:
                        return {"status": "skipped", "summon_replied": True,
                                "why": "boss 已不在，今日已召唤 %d/%d 次，当天停止" % (have, cap)}
                    resummon = True
                    break
                if any(k in reply for k in ("用尽", "用完", "次数已达", "已达上限", "次数已用完")
                       + _HEHUAN_EXHAUSTED_KEYS):
                    # 待打标记直接进技能循环时（没再发「合欢魔主」），额度用尽回执会
                    # 在这里出现：校准到 cap 并当天停发，理由同召唤查询处。
                    have = mark_exhausted("skill_reply", reply)
                    return {"status": "skipped", "summon_replied": True,
                            "why": "游戏回执今日召唤次数已用尽，已校准 %d/%d，当天停止"
                                   % (have, cap)}
                # 2026-11-23 用户：技能回复带 cd: 字样=该技能冷却中不可用，轮流发另一个，
                # 不把「技能还没冷却好」当成沉默/失败。用 BOSS_SKILLS 的技能名做匹配，
                # 兼容面板格式（【神威斩】cd:00:26:44）和裸 cd 字样。
                if _reply_skill_cooling(reply, skill_key):
                    skipped_cd.append(skill_key)
                    continue
            if resummon:
                continue  # boss 消散 → 当场重召接着打；当天 cap 次用尽后上面会拦截
            if killed_in is None:
                settle(False, why="10 轮未结算，挂待打标记下轮继续", skipped_cd=skipped_cd)
            return {"status": "sent", "summon_replied": True, "killed_in": killed_in,
                    "skipped_cd": skipped_cd}
        return {"status": "skipped",
                "why": "当场重召后 boss 仍不存在（今天第 %d 次空回执），等下一轮；"
                       "累计 %d 次后当天停发" % (gone_streak(), GONE_BUDGET)}
    if kind == "equip":
        # 装备升级：角色每升一级才发一次「批量免费一键升级#1#2...」（只花免费次数，
        # 覆盖页面勾选的槽位，默认 1~14 全部槽位）。装备等级上限=角色等级；
        # 角色没升级时上限不动，跳过不发。
        sec = cfg.equip or {}
        tpl = str(sec.get("batch_command") or "").strip()
        if not tpl:
            return {"status": "skipped", "why": "equip 段没配 batch_command"}
        slots = (task or {}).get("equip_slots")
        if slots is None:
            slots = sec.get("slots")
        if slots is None:
            slots = list(range(1, 15))
        try:
            slots = [int(x) for x in slots]
        except (TypeError, ValueError):
            return {"status": "failed", "why": "装备升级序号配置非法"}
        slots = sorted(s for s in dict.fromkeys(slots) if 1 <= s <= 14)
        if "{slots}" in tpl:
            if not slots:
                return {"status": "skipped", "why": "没勾选装备升级序号（页面勾选后保存）"}
            cmd = tpl.replace("{slots}", "".join("#%d" % s for s in slots))
        else:
            # 旧配置直接写完整指令，保持兼容
            cmd = tpl
        role = parse_role(_query_reply(cfg, win, scale, "角色", accept=lambda b: "等级" in b, timeout=20, changed=False))
        char_level = int(role.get("level", 0) or 0)
        if not char_level:
            # 群里刷屏时回复可能被顶出可视区（重发两轮仍读不到）：有缓存等级就
            # 按缓存跳过（升级窗口只是晚一天，页面「立即执行」可手动补），没缓存才失败
            prev = None
            if state is not None:
                prev = (state.data.get("equip_level") or {}).get("level")
            if prev is not None:
                return {"status": "skipped", "why": "角色等级读不出，按上次等级 %s 跳过" % prev}
            return {"status": "failed", "why": "角色等级读不出"}
        prev = None
        if state is not None:
            prev = (state.data.get("equip_level") or {}).get("level")
        if prev is not None and char_level <= int(prev):
            return {"status": "skipped", "why": "角色等级 %d 没变，装备等级上限没动" % char_level, "char_level": char_level}
        step = _send_plain(cfg, win, scale, cmd)
        if state is not None:
            state.data["equip_level"] = {"level": char_level, "at": time.time()}
            state.save()
        return {"status": "sent", "char_level": char_level, "command": cmd,
                "slots": slots, "ok": step["ok"]}
    if kind == "equip_strengthen":
        return _run_equip_strengthen(cfg, win, scale, state, task)
    if kind == "zhenling":
        # 阵灵觉醒：用户 2026-11-19 决定——单件/一键觉醒全部本人手动（阵灵>10 才会
        # 一键，否则越觉醒越低）。脚本绝不发觉醒指令，只发「装备」把 10 槽进度记台账。
        equip_accept = lambda b: "指令提示" in b or "取下#序号" in b
        blob = _query_reply(cfg, win, scale, "装备", accept=equip_accept, timeout=20, changed=False)
        pieces = parse_equip(blob)
        if not pieces or not any(p.get("progress") is not None for p in pieces):
            return {"status": "failed", "why": "装备回复读不出阵灵进度"}
        if state is not None:
            record_ledger(cfg, "zhenling", event="progress", pieces=pieces)
        return {
            "status": "skipped",
            "why": "觉醒由你本人决定，脚本只记录进度",
            "pieces": pieces,
        }
    if kind == "zhenling_auto":
        # 2026-11-28 用户新规则：一键觉醒阵灵改为自动，但只处理进度 <65%
        # 且背包对应阵灵 >20 的槽位；65% 以上仍由本人手动。
        return _run_zhenling_auto(cfg, win, scale, state, task)
    if kind == "zhenfa":
        # 阵法逐件升级：先查「我的阵法」，目标槽位未刻画就先发「刻画#N#X」；
        # 之后按优先级逐件发「升级阵法#N」，若升级回复仍提示未刻画，补刻后重试一次。
        # 槽位清单 = 页面覆盖（task.slots）> config zhenfa.upgrade_slots；
        # 清单内的先后顺序再按 zhenfa.upgrade_priority（卦位）重排，见下。
        sec = cfg.zhenfa or {}
        slots = (task or {}).get("slots") if task else None
        if slots is None:
            slots = sec.get("upgrade_slots") or []
        slots = [int(x) for x in slots]
        if not slots:
            return {"status": "skipped", "why": "没配升级槽位顺序（页面留空=用 config zhenfa.upgrade_slots）"}
        slots = list(dict.fromkeys(slots))
        panel_accept = lambda b: "八卦阵法" in b or "已激活" in b or "刻画" in b or "生效" in b
        panel = _query_reply(cfg, win, scale, "我的阵法", accept=panel_accept,
                             timeout=20, changed=False)
        pieces_by_slot = {p["slot"]: p for p in parse_zhenfa(panel)["pieces"]
                          if isinstance(p.get("slot"), int)}
        # 2026-12-13：「缺口」段才是这版面板给目标卦位的地方，补进槽位表，
        # 否则未刻画的槽位读不到卦位会被跳过（升级又被拒「尚未刻画」）。
        for gap in parse_zhenfa_gaps(panel):
            pieces_by_slot[gap["slot"]] = {"slot": gap["slot"], "mark": gap["mark"],
                                           "carved": False, "name": gap.get("name")}
        # 升级优先级（用户 2026-12-06 阵法图鉴）：按槽位当前刻画的卦位被动价值排序，
        # 默认 巽(减CD) > 乾(单体连击) > 兑(比例伤害) > 离(群攻) > 坤(续航)
        # > 艮(减伤) > 坎(反击) > 震(防守控制)；生门/开门无独立被动，排最后。
        # 同优先级保持 upgrade_slots 原顺序（sorted 稳定）；面板读不出卦位的槽位
        # 同样排最后，不因为读不出就跳过升级。不配 upgrade_priority 时沿用旧顺序。
        priority = [m for m in (sec.get("upgrade_priority") or []) if m in ZHENFA_MARKS]
        if priority:
            rank = {m: i for i, m in enumerate(priority)}
            slots = sorted(slots, key=lambda s: rank.get(
                (pieces_by_slot.get(s) or {}).get("mark"), len(rank)))
        carve_accept = lambda b: "刻画" in b or "成功" in b or "不足" in b or "缺" in b or "未刻画" in b
        carved = []
        for slot in slots:
            piece = pieces_by_slot.get(slot)
            if not piece or piece.get("carved", True) or piece.get("mark") not in ZHENFA_MARKS:
                continue
            cmd = "刻画#%d#%s" % (slot, piece["mark"])
            reply = _query_reply(cfg, win, scale, cmd, accept=carve_accept,
                                 timeout=20, changed=False)
            carved.append({"slot": slot, "mark": piece["mark"], "reply": reply, "ok": bool(reply)})
        upgrade_accept = lambda b: "阵" in b or "不足" in b or "缺" in b or "成功" in b or "刻画" in b or "未刻画" in b
        items = []
        for slot in slots:
            item = {"slot": slot, "carved": [], "retries": 0}
            blob = ""
            for attempt in range(2):
                blob = _query_reply(cfg, win, scale, "升级阵法#%d" % slot,
                                    accept=upgrade_accept, timeout=20, changed=False)
                hint = parse_zhenfa_carve_hint(blob)
                if attempt == 0 and hint:
                    cmd = "刻画#%d#%s" % (hint["slot"], hint["mark"])
                    carve_reply = _query_reply(cfg, win, scale, cmd, accept=carve_accept,
                                               timeout=20, changed=False)
                    item["carved"].append({"slot": hint["slot"], "mark": hint["mark"],
                                           "reply": carve_reply, "ok": bool(carve_reply)})
                    item["retries"] = 1
                    continue
                break
            item["reply"] = blob
            item["ok"] = bool(blob)
            items.append(item)
        if state is not None:
            record_ledger(cfg, "zhenfa", event="upgrade", panel=panel, carved=carved, items=items)
        return {"status": "sent", "panel": panel, "carved": carved, "items": items}
    if kind == "zhenfa_carve":
        return _run_zhenfa_carve(cfg, win, scale, state, task)
    if kind == "xp_card":
        # 双倍经验卡补货（用户 2026-11-27 改）：查「状态」剩余时长，低于阈值
        # （默认 24h）或没卡时，一次买 10 张（金币购买#22*10，50万/张共500万），
        # 买完立刻发「使用#双倍经验卡*10」把 10 张用掉。剩余充足不动；状态读不出
        # 绝不买（防误花金币）；每天最多补一次，买过记 state 防重复。
        # 指令/阈值都可配：xp_card.buy_cmd / use_cmd / threshold_hours。
        if state is None:
            return {"status": "failed", "why": "缺状态"}
        sec = cfg.raw.get("xp_card") or {}
        buy_cmd = str(sec.get("buy_cmd") or "金币购买#22*10")
        use_cmd = str(sec.get("use_cmd") or "使用#双倍经验卡*10")
        try:
            threshold_min = max(0, int(float(sec.get("threshold_hours", 24))) * 60)
        except (TypeError, ValueError):
            threshold_min = 24 * 60
        day = time.strftime("%Y-%m-%d")
        prev = state.data.get("xp_card") or {}
        if prev.get("day") == day and prev.get("bought"):
            return {"status": "skipped", "why": "今天已买过经验卡，不再重复买"}
        blob = _query_reply(cfg, win, scale, "状态",
                            accept=lambda b: "当前血量" in b or "血量" in b,
                            timeout=20, changed=False)
        if not blob:
            # 2026-12-01：瞬时读失败返回 failed（不占 at 时点），08:25 宽限期内重试
            return {"status": "failed", "why": "状态读不出，不买（防误花金币）"}
        left = parse_xp_left(blob) if "双倍" in blob else None
        explicit_expired = any(k in blob for k in ("过期", "到期", "失效"))
        no_card = ("双倍" not in blob) or explicit_expired or left == 0
        # 有「双倍」字样但读不出剩余、又没明说过期：保守跳过，绝不盲买。
        unreadable = ("双倍" in blob and left is None and not explicit_expired)
        if unreadable:
            why = "双倍经验卡剩余时间读不出，保守跳过"
            record(cfg, "xp_card", action="skip", why=why, blob=blob[:160])
            return {"status": "failed", "why": why}
        if not no_card and left is not None and left >= threshold_min:
            h, m = divmod(left, 60)
            why = "双倍经验卡剩余%dh%dm（≥%dh阈值），无需补货" % (h, m, threshold_min // 60)
            record(cfg, "xp_card", action="skip", why=why, blob=blob[:160])
            return {"status": "skipped", "why": why}
        # 需要补货：一次买 10 张 + 立刻用掉。
        buy = _query_reply(cfg, win, scale, buy_cmd,
                           accept=lambda b: "购买" in b or "成功" in b or "双倍" in b or "金币" in b,
                           timeout=20)
        use = _query_reply(cfg, win, scale, use_cmd,
                           accept=lambda b: "使用" in b or "成功" in b or "生效" in b or "经验" in b or "双倍" in b,
                           timeout=20)
        state.data["xp_card"] = {"day": day, "bought": True, "at": time.time(),
                                 "buy_cmd": buy_cmd, "use_cmd": use_cmd, "left_before": left}
        state.save()
        record_ledger(cfg, "xpcard", event="buy_and_use", buy_cmd=buy_cmd, use_cmd=use_cmd,
                      confirmed=bool(buy), used=bool(use), reply=(buy or "")[:160],
                      use_reply=(use or "")[:160])
        if buy:
            # 金币商店购买台账：双倍经验卡 50万/张，一次买 10 张共 500 万。
            record_ledger(cfg, "goldshop", event="buy", item="双倍经验卡", qty=10,
                          gold=5000000, cmd=buy_cmd)
        record(cfg, "xp_card", action="buy_and_use", confirmed=bool(buy), used=bool(use),
               reply=(buy or "")[:160], use_reply=(use or "")[:160])
        why = "经验卡不足/已无，已发 %s（10张）+ %s（用掉）" % (buy_cmd, use_cmd)
        if not buy or not use:
            why += "（回复读不到无法确认）"
        return {"status": "sent", "bought": True, "used": bool(use),
                "steps": [buy_cmd, use_cmd], "why": why}
    if kind == "zhengba":
        # 争霸交战（用户 2026-11-21 重定；2026-11-28 定稿节奏）：
        # 单数点 :00~:50 窗口内**每 5 分钟把 a/q/w/e 四个技能各发一遍**，
        # :50 一到就停（窗口左闭右开；:50 起是六界榜单的时段）。
        # 技能 cd 本身就是 5 分钟，所以不再「按面板 cd 抠哪个好了发哪个」——
        # 面板只在两处用：① 面板自己写着「未应援」→ 当天熔断（省掉四条白发）；
        # ② 面板读不出 → 本轮跳过（不盲发，避免对着错群刷屏）。
        # 争霸不写共用技能池（乱斗/秘境/世界boss 各自算），避免连坐。
        if state is None:
            return {"status": "failed", "why": "缺状态"}
        day = time.strftime("%Y-%m-%d")
        if (state.data.get("zhengba_halt") or "") == day:
            return {"status": "skipped",
                    "why": "今日未应援，已停发争霸技能（等下一场应援成功后自动恢复）"}
        sec = cfg.zhengba or {}
        skills = [str(s) for s in (sec.get("skills") or ["a"])]
        if not skills:
            return {"status": "skipped", "why": "zhengba.skills 没配技能"}
        interval = int((task or {}).get("interval_sec") or 300)
        if interval <= 0:
            interval = 300
        now = time.time()
        nxt = state.data.get("zhengba_next")
        if nxt and now < nxt:
            return {"status": "skipped",
                    "why": "本轮已发（每 %d 分钟一轮），%d 秒后再发"
                           % (max(1, interval // 60), int(nxt - now))}
        # 2026-12-01：单数点 :50 交战结束。最后一轮离 :50 不足 20 秒时，
        # 连发 4 条 + 收回复会跨过 :50，直接不发（用户：50 分后不要再发技能）。
        # 2026-12-02 用户又问「50 分不是让停吗，为什么还在发」：上一版只查了
        # 入场那一下，面板查询本身最长 20s、四条连发 3s+，入场剩 20~30 秒时
        # 仍会把出手拖到 :50 之后（游戏回「当前不在进攻阶段」）。现在入场留
        # 30 秒；面板查完再复核一次，剩不到 10 秒就不发。
        spans = (task or {}).get("window") or []
        span = in_time_spans(spans, datetime.now())

        def _secs_left():
            dt = datetime.now()
            return end_sec - (dt.hour * 3600 + dt.minute * 60 + dt.second)

        if spans and not span:
            return {"status": "skipped",
                    "why": "不在争霸进攻窗口（单数点 :00-:50），本轮不发技能"}
        if span:
            end_hhmm = span.split("-")[1]
            end_sec = safety.parse_hhmm(end_hhmm) * 60
            left = _secs_left()
            if left <= 30:
                return {"status": "skipped",
                        "why": "临近 %s 收场（剩 %d 秒），留够查面板+连发时间，本轮不发技能"
                               % (end_hhmm, max(0, left))}
        blob = _query_reply(cfg, win, scale, "争霸技能",
                            accept=lambda b: "争霸" in b or "冷却" in b or "cd" in b.lower() or "可用" in b,
                            timeout=20, changed=False)
        if not blob:
            # 面板读不出时把原因也记进台账，否则「一条争霸都不发」
            # 在台账里完全看不出来（只能看到没结果）。
            record_ledger(cfg, "zhengba", event="panel_unreadable",
                          task=(task or {}).get("name"))
            return {"status": "skipped", "why": "争霸技能回复读不出，跳过本轮"}
        # 面板读到就压住下一轮：固定按任务间隔（默认 5 分钟），不再被面板 cd
        # 提前放宽（旧逻辑会把下次检查压到最早 cd 结束，导致 1~2 分钟就再发一轮）。
        state.data["zhengba_next"] = now + interval
        state.save()
        ready, _ = parse_zhengba_board(blob, now)
        ready_keys = [s for s in skills if ready.get(s)]
        # 用户 2026-11-28：除了主号，其他号只发「争霸技能」看冷却时间、不发 争霸#x。
        # 面板刚查过，冷却时间就在日志/状态里，本轮到此为止（不发指令也不落台账，
        # 免得每个号每场十条 watch 把台账刷满）。
        can_fire, who = _zhengba_can_fire(cfg)
        if not can_fire:
            record(cfg, "zhengba", action="watch", ready=ready_keys, blob=blob[:120])
            return {"status": "skipped",
                    "why": "本机(%s)只查冷却不发技能（只有主号进攻），就绪：%s"
                           % (who, "、".join(ready_keys) or "无"),
                    "ready": ready_keys}
        if "未应援" in blob or "尚未应援" in blob:
            state.data["zhengba_halt"] = day
            state.save()
            record(cfg, "zhengba", action="halt", why="未应援(面板)")
            record_ledger(cfg, "zhengba", event="halt",
                          task=(task or {}).get("name"), why="未应援",
                          reply=blob[:160])
            return {"status": "halted",
                    "why": "面板显示未应援，今日争霸停止（等明日应援）"}
        # 面板查询可能耗掉十几秒：出手前再复核一次，剩不到 10 秒就不发，
        # 免得四条技能拖过 :50 被游戏拒（2026-12-02 用户）。
        if span:
            left = _secs_left()
            if left <= 10:
                state.data["zhengba_next"] = now + interval
                state.save()
                return {"status": "skipped",
                        "why": "查完面板仅剩 %d 秒到 %s，本轮不发技能"
                               % (max(0, left), end_hhmm)}
        # 四个技能一次性连发：不再逐条等回复（每轮只查一次面板、只等一次回执）
        cmds = ["争霸#%s" % s for s in skills]
        pre = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale, cmds)
        # 2026-12-18 用户：回复「你尚未应援归属任意阵营，无法发起进攻！」= 没应援，
        # 收到就停发争霸技能（下一场应援成功再发）。快模式也要等这条回复（最长 4 秒），
        # 否则回复读空、每 5 分钟白发一整场。
        hit_blob = _collect_burst_replies(cfg, win, pre, want=len(cmds),
                                          accept=_is_zhengba_reply,
                                          settle=1.0, timeout=4.0, ignore_fast=True)
        fired = [{"skill": s, "ok": snd["ok"]} for s, snd in zip(skills, sends)]
        if "不在进攻阶段" in hit_blob or "静待开战" in hit_blob:
            # 2026-12-02：游戏已收场（:50 之后）。记录清楚，下一轮按间隔再来。
            record_ledger(cfg, "zhengba", event="past_window",
                          task=(task or {}).get("name"), reply=hit_blob[:160])
            return {"status": "skipped", "fired": fired,
                    "why": "回复显示已过进攻时段（静待开战），本轮停止"}
        if ("未应援" in hit_blob or "尚未应援" in hit_blob
                or "无法发起进攻" in hit_blob):
            state.data["zhengba_halt"] = day
            state.save()
            record(cfg, "zhengba", action="halt", why="未应援", fired=fired)
            record_ledger(cfg, "zhengba", event="halt",
                          task=(task or {}).get("name"), why="未应援",
                          fired=fired, reply=hit_blob[:160])
            return {"status": "halted",
                    "why": "回复显示未应援/无法发起进攻，已停发争霸技能（下一场应援成功后恢复）",
                    "fired": fired}
        record(cfg, "zhengba", action="fire", fired=fired, reply=hit_blob[:200],
               ready=ready_keys)
        record_ledger(cfg, "zhengba", event="fire",
                      task=(task or {}).get("name"), fired=fired,
                      ready=ready_keys,
                      reply=hit_blob[:160])
        return {"status": "sent", "fired": fired,
                "why": "已连发 %s（每 %d 分钟一轮）"
                       % ("、".join(cmds), max(1, interval // 60))}
    if kind == "paiwei":
        return _run_paiwei(cfg, win, scale, state)
    if kind == "worldboss":
        return _run_worldboss(cfg, win, scale, state)
    if kind == "daguai":
        return _run_daguai(cfg, win, scale, state, task)
    if kind == "zhaixing_tower":
        return _run_zhaixing_tower(cfg, win, scale, state, task)
    if kind == "lunhui_boss":
        return _run_lunhui_boss(cfg, win, scale, state, task)
    if kind == "xixing":
        return _run_xixing(cfg, win, scale, state, task)
    if kind == "jiuzhou":
        return _run_jiuzhou(cfg, win, scale, state, task)
    if kind == "luandou":
        return _run_luandou(cfg, win, scale, state)
    if kind == "xiezu":
        return _run_xiezu(cfg, win, scale, state, task)
    if kind == "letai_signup":
        return _run_letai_signup(cfg, win, scale, state, task)
    if kind == "letai":
        return _run_letai(cfg, win, scale, state, task)
    if kind == "letai_status":
        return _run_letai_status(cfg, win, scale, state)
    if kind == "level10":
        return _run_level10(cfg, win, scale, state, task)
    raise ValueError("未知 routine %r" % kind)


def _run_xixing(cfg, win, scale, state, task=None):
    """西行证道（用户 2026-11-21，2026-11-28 改节奏）：只闯劫难 + 遇妖魔斩妖魔
    a/q/w/e 四技能，绝不发斗法#a。

    一轮：查「我的西行路」→ 停机判定（活动结束/抵达81难/金币不足）→ 冷却判定
    → 有妖魔才连发「斩妖魔#a/q/w/e」（用户 2026-11-28：四个技能一起发；没妖魔
    就一条都不发，直接等下一轮）→ 发一次「闯劫难」（attempts=1，绝不因回复读不到
    而重发消耗指令）。间隔 600 秒 = 用户要的「每十分钟发一次闯劫难」。
    81/81 是终点：最后一关必须斩妖魔，斩完当天收工，**不在这里领功德** ——
    「领取#证道功德」要等活动 22:00 结束后发（用户 2026-11-28 22:5x），交给
    xixing_finish（22:00-23:30）那一轮发一次。
    「我的西行路」读不出时按距上次闯劫难的间隔兜底，防 OCR 抖动整晚空转；
    状态读不出时不自动斩妖魔（避免盲打）。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    sec = cfg.xixing or {}
    interval = int(sec.get("interval_sec", 600) or 600)
    max_slay = int(sec.get("max_slay_per_round", 3) or 3)
    slay_skills = [str(s) for s in (sec.get("slay_skills") or ["a", "q", "w", "e"])]
    day = time.strftime("%Y-%m-%d")
    data = state.data.setdefault("xixing", {})
    # 上一轮冷却写的 tasks[name].next_fire_at 把本轮放行了：进来就消费掉，
    # 避免残留影响下一轮调度（due 只读不删）。
    tname = (task or {}).get("name")
    if tname:
        state.data.setdefault("tasks", {}).setdefault(tname, {}).pop("next_fire_at", None)
    # 22:00 收尾任务（xixing_finish）要在白天那轮「到 81 停机」之后接着领功德，
    # 所以先在停机判断之前把它认出来（用户 2026-11-28：22 点发 领取#证道功德）。
    finish_only = bool((task or {}).get("finish_only"))
    if data.get("day") != day:
        data.update(day=day, halt_day=None, halt_reason=None, count=0,
                    last_nan_at=0, reward_day=None, reward_skip_day=None,
                    reward_skip_reason=None, final_day=None, final_cleared=False)
    # 收尾任务今晚已判定「证道不了」（没到 81 / 妖王没斩）：不再每 5 分钟发一次
    # 「我的西行路」去刷群、也不再重试领取。
    if finish_only and data.get("reward_skip_day") == day:
        return {"status": "skipped",
                "why": "收尾任务：今晚已判定无法证道（%s），不再重试"
                       % (data.get("reward_skip_reason") or "未达条件")}
    stale_halt = None
    if data.get("halt_day") == day:
        reason = data.get("halt_reason") or "活动结束/通关"
        if finish_only and data.get("reward_day") != day:
            # 收尾任务的活就是补发功德：白天「81/81 已到终点」这类停机不能
            # 把它一起挡掉，交给下面的 finish_only 分支自己判断。
            stale_halt = None
        # 自愈：旧解析把面板说明里的「第81难妖王」当成层数，误写过
        # 「已抵达 81 难通关」的当日停机（11-28 mac / VM 都踩了）。这种条目不
        # 直接信，先查一次面板复核；层数 <81 就当场解除，省得白等一天。
        # final_day 是今天亲眼确认过 81 的标记：有它就说明停机是真的，别再复核
        # （否则每 10 分钟白查一次面板）。
        elif ("81" in reason
              and ("通关" in reason or "抵达" in reason or "终点" in reason)
              and data.get("final_day") != day):
            stale_halt = reason
        else:
            return {"status": "skipped", "why": "今日已停：%s" % reason}

    def halt(reason, **extra):
        # 注意：status 不能用 "halted"——run_loop 见到它会退出整个调度循环
        data.update(halt_day=day, halt_reason=reason)
        state.save()
        record(cfg, "xixing_halt", reason=reason, **extra)
        record_ledger(cfg, "xixing", event="halt", reason=reason, **extra)
        return {"status": "skipped", "why": reason, **extra}

    def slay():
        """斩妖魔：一次连发 a/q/w/e 四个技能（用户 2026-11-28）。

        读不到回复 / 败退 / 技能全在冷却就停手，绝不盲目连打；确认斩杀即收工。
        一轮四个技能，最多 max_slay_per_round 轮。
        """
        logs = []
        cmds = ["斩妖魔#%s" % s for s in slay_skills]
        for rnd in range(max(1, max_slay)):
            pre = _pre_sky_block(cfg, win)
            sends = _burst_send(cfg, win, scale, cmds)
            hit = _collect_burst_replies(cfg, win, pre, want=len(cmds),
                                         accept=_is_xixing_slay_reply)
            logs.append({"round": rnd + 1,
                         "ok": [s.get("ok") for s in sends],
                         "reply": (hit or "")[:200]})
            if not hit:
                return False, logs, "斩妖魔无回复，停止（不盲目连打）"
            if any(k in hit for k in ("败退", "战败", "被击败", "失败", "后退3层", "退3层")):
                return False, logs, "斩妖魔败退（掉 3 层），本轮停"
            if any(k in hit for k in ("斩杀", "击杀", "击败", "通关", "胜利", "通过", "已斩")):
                return True, logs, "妖王已斩"
            if "冷却" in hit:
                return False, logs, "斩妖魔技能冷却中，本轮停"
        return False, logs, "%d 轮斩妖魔未确认过关" % max_slay

    def claim_reward():
        """领「证道功德」（用户 2026-11-28 22:5x：西行任务 22 点发）.

        游戏侧「领取#证道功德」要等活动 22:00 结束才生效，所以 81/81 斩完妖王
        当场不发，统一由 xixing_finish（22:00-23:30）发一次。
        当天只领一次：`reward_day` 落 state，重启/state 被覆盖也不会重复发。
        """
        if data.get("reward_day") == day:
            return ""
        reply = _query_reply(
            cfg, win, scale, "领取#证道功德",
            accept=_is_xixing_reward_reply,
            timeout=15, attempts=1,
        )
        data["reward_day"] = day
        state.save()
        record(cfg, "xixing_reward", confirmed=bool(reply), reply=(reply or "")[:160])
        record_ledger(cfg, "xixing", event="reward", confirmed=bool(reply),
                      reply=(reply or "")[:200])
        return reply

    def finish_81(parsed, source):
        """81/81：最后一关必须斩妖魔（有才斩），斩完当天收工，功德等 22 点再领。

        用户 2026-11-28：到 81 层的最后一关是妖王，必须先斩妖魔才能证道；
        斩不过就本轮收手、下轮再试，绝不在 81 层白刷闯劫难（100 万金币/次）。

        「领取#证道功德」不在这里发：领取要等活动 22:00 结束才生效（用户
        2026-11-28 22:5x），统一交给 xixing_finish 那一轮发一次。
        22:00 之后（finish_only）也不再斩：实测 22:26 发的四条斩妖魔全被游戏
        挡回「❌ 斩妖魔仅在 西行闯关时段开放」。
        """
        pending = bool(parsed.get("pending_demon") or info.get("pending_demon"))
        logs = []
        if pending:
            cleared, logs, why = slay()
            record_ledger(cfg, "xixing", event="slay", cleared=cleared, why=why,
                          replies=logs, at="81", source=source)
            if not cleared:
                return {"status": "sent",
                        "why": "81/81 最后一关妖魔未斩：%s（下轮再试）" % why,
                        "slay": logs}
        data["final_cleared"] = True
        data["final_day"] = day
        state.save()
        extra = {}
        if logs:
            extra["slay"] = logs
        return halt("81/81 已到终点（最后一关已处理），22:00 收尾发 领取#证道功德",
                    **extra)

    road = _query_reply(
        cfg, win, scale, "我的西行路",
        # 收窄 accept：旧版带「结束/难/层」等泛词，VM 上把「我的状态…结束双修」
        # 这类的错块当成了西行面板（2026-11-28 实测 blob 是双修面板）。
        accept=_is_xixing_road_reply,
        timeout=20, changed=False,
    )
    info = parse_xixing_road(road)
    record_ledger(cfg, "xixing", event="road", parsed=info, blob=(road or "")[:200])
    if stale_halt:
        layer = info.get("layer")
        if layer is not None and layer < 81:
            data.update(halt_day=None, halt_reason=None)
            state.save()
            record_ledger(cfg, "xixing", event="halt_cleared", reason=stale_halt, layer=layer)
        elif layer == 81:
            # 81 是真的：这条停机理应作废，转去收尾（斩最后一关 + 领功德）。
            # 2026-11-28 22:13 旧代码在真 81 上写了「已抵达 81 难通关」的停机，
            # 新逻辑如果继续认这条，就永远走不到 finish_81。
            data.update(halt_day=None, halt_reason=None)
            state.save()
            record_ledger(cfg, "xixing", event="halt_cleared", reason=stale_halt,
                          layer=layer, note="81 属实，转入收尾")
        else:
            return {"status": "skipped",
                    "why": "今日已停：%s（面板读不出层数，下轮再查）" % stale_halt}
    # ---- 22:00 收尾（xixing_finish）：只发「领取#证道功德」----
    # 用户 2026-11-28 22:5x：「西行任务 22 点发 领取#证道功德」。领取指令要等
    # 活动 22:00 结束才生效，所以 81/81 斩完当场不领，统一在这里发一次。
    # 这段必须在「活动已结束」判定之前：22:00 一过面板就会报活动结束，判早了
    # 就永远走不到领功德这一步。22:00 后斩妖魔已被游戏关闭（22:26 实测四条全被
    # 「斩妖魔仅在 西行闯关时段开放」挡回），这里一条斩妖魔都不发。
    if finish_only:
        if data.get("reward_day") == day:
            return {"status": "skipped", "why": "收尾任务：今日功德已领，不再发"}
        layer = info.get("layer")
        pending = bool(info.get("pending_demon"))
        # state 里今天亲眼确认过「最后一关已斩」就直接领；面板读不出（OCR 抖动
        # /群刷屏）也按最有利情况发一次 —— 领取不烧金币，宁可多发一条也别把
        # 整周的证道功德漏掉。
        confirmed = data.get("final_day") == day or bool(data.get("final_cleared"))
        if not confirmed and layer is not None:
            if layer < 81:
                data["reward_skip_day"] = day
                data["reward_skip_reason"] = "当前 %s/81 未到终点" % layer
                state.save()
                return halt("收尾任务：当前 %s/81 未到终点，22:00 后斩妖魔已关，今晚无法证道"
                            % layer)
            if pending:
                data["reward_skip_day"] = day
                data["reward_skip_reason"] = "81/81 但妖王未斩"
                state.save()
                return halt("收尾任务：81/81 但妖王未斩，22:00 后斩妖魔已关，今晚无法证道")
        reward = claim_reward()
        return halt("22:00 收尾：已发 领取#证道功德（%s）"
                    % ("已回" if reward else "无回复"), reward=bool(reward), layer=layer)
    if info.get("ended"):
        return halt("活动已结束/未开始，今日停发闯劫难")
    if info.get("no_coin"):
        return halt("金币不足，今日停发闯劫难")
    # 81/81 是终点：最后一关先斩妖魔，功德不在这里领（22:00 收尾任务发）
    if info.get("finished") or info.get("layer") == 81:
        return finish_81(info, "road")
    if info.get("cooldown_sec"):
        cd = int(info["cooldown_sec"])
        # 按游戏真实冷却到点重排本轮：cd>0 用 cd+缓冲；cd=-1（冷却中但读不出秒数）
        # 退到 60 秒轮询，尽快抓到冷却结束的空窗，别死等 10 分钟把窗口让给手动发。
        wait = cd + 10 if cd > 0 else 60
        if tname:
            state.data.setdefault("tasks", {}).setdefault(tname, {})["next_fire_at"] = time.time() + wait
            state.save()
        return {"status": "skipped",
                "why": "闯劫难冷却中（%s 秒），%ds 后重试" % (cd, wait), "parsed": info}

    now = time.time()
    last_nan = float(data.get("last_nan_at") or 0)
    # 面板读得到且上面已通过冷却判定（info 无 cooldown_sec）时直接放行——游戏真实
    # 冷却 (~8.5 分钟) 比本地 interval (10 分钟) 短，再用 interval 二次拦会白等 ~2
    # 分钟，把无冷却窗口让给用户手动发。只有面板读不出时才退回间隔兜底防盲发。
    panel_readable = bool(road) and bool(info)
    if not panel_readable and last_nan and (now - last_nan) < interval:
        return {"status": "skipped",
                "why": "距上次闯劫难 %.0fs < %ds，跳过（防冷却中静默空发）" % (now - last_nan, interval)}

    slay_logs = []
    if road and info.get("pending_demon"):
        cleared, slay_logs, why = slay()
        record_ledger(cfg, "xixing", event="slay", cleared=cleared, why=why, replies=slay_logs)
        if not cleared:
            return {"status": "sent", "why": "待斩妖魔：%s，本轮不闯（防卡点空发）" % why,
                    "slay": slay_logs, "parsed": info}

    # 消耗指令只发一次：attempts=1，绝不因回复读不到而重发（100 万金币/次）
    reply = _query_reply(cfg, win, scale, "闯劫难", accept=_is_xixing_nan_reply,
                         timeout=20, attempts=1)
    data["last_nan_at"] = now
    data["count"] = int(data.get("count") or 0) + 1
    state.save()
    after = parse_xixing_road(reply)
    record_ledger(cfg, "xixing", event="nan", no=data["count"], layer=info.get("layer"),
                  confirmed=bool(reply), parsed=after, reply=(reply or "")[:200])
    if after.get("ended"):
        return halt("活动已结束，今日停发闯劫难")
    if after.get("no_coin"):
        return halt("金币不足，今日停发闯劫难")
    # 这一闯刚好到 81：立刻打最后一关，收工等 22:00 收尾任务领功德
    if after.get("finished") or after.get("layer") == 81:
        out = finish_81(after, "nan")
        out.setdefault("no", data["count"])
        return out

    # 落点刚好 9 的倍数：本轮就把妖王打了，不用等下一轮（用户授权自动打）
    if reply and after.get("pending_demon"):
        cleared, more, why = slay()
        slay_logs += more
        record_ledger(cfg, "xixing", event="slay", cleared=cleared, why=why, replies=more)
    out = {
        "status": "sent", "command": "闯劫难", "confirmed": bool(reply),
        "layer": info.get("layer"), "no": data["count"],
        "why": "已发闯劫难%s" % ("（回复读不到，按发送回执记账）" if not reply else ""),
    }
    if slay_logs:
        out["slay"] = slay_logs
    return out


RE_JIUZHOU_DEFEND = re.compile(
    r"(驻守|防守中|本宗请用.{0,8}九州防守|本宗已(?:占领|占据|占))"
)

# 指令大全（2026-11-22）：九州进攻#a 外宗优先打守军、清空再打城防；
# 九州攻城#a 外宗优先扣城防、城破再打守军；九州防守#a 本宗占州驻守。
# 只有游戏明确回「请用【九州攻城】/无守军请攻城」才切攻城，避免说明文字误判。
RE_JIUZHOU_SIEGE = re.compile(
    r"(本宗请用.{0,8}九州攻城|(?:守军已?清空|无守军).{0,12}(?:请用|改用|可用).{0,8}攻城)"
)

# 2026-11-27 实测：周五 20:48 明明在窗口内，发「九州进攻#a」仍回
# 「❌ 九州进攻仅 周五 20:00~21:00 开放」。这不是"该改发防守/攻城"能救的，
# 而是该号本周没有参战资格（未入宗满 1 小时 / 本周未报名 / 州郡已锁），
# 换指令也没用。识别到就当日停手，别每 150 秒往群里刷一条同样的无效指令。
RE_JIUZHOU_CLOSED = re.compile(
    r"仅.{0,20}开放|未开放|不在开放(?:时间|时段)|活动(?:尚未|还未|未)开始|活动已结束"
)

JIUZHOU_CMD = {
    "attack": "九州进攻#a",
    "defend": "九州防守#a",
    "siege": "九州攻城#a",
}

# 2026-12-18 实测：19:46 发「前往#雍州」被拒「❌ 九州赶路仅周五 20:00~20:30
# 开放」，整晚停在「位置:未入场」，进攻全空发 → 领奖回「你未参与本周九州战场」。
JIUZHOU_TRAVEL_OPEN = ("20:00", "20:30")
RE_JIUZHOU_NOT_ENTERED = re.compile(r"未入场|尚未入场|未进入(?:战场|九州)")


def jiuzhou_travel_open(hm=None):
    """当前是否在九州赶路开放时段（20:00~20:30）；hm 可传 "HH:MM" 便于测试。"""
    hm = hm or time.strftime("%H:%M")
    return JIUZHOU_TRAVEL_OPEN[0] <= hm <= JIUZHOU_TRAVEL_OPEN[1]

# 九州州郡顺序，与游戏「全服九州战场」里的序号 1~9 一一对应（2026-12-04 实测）。
# 群里指挥/用户发「九州#5」时按这张表映射成州名，再发「前往#冀州」赶路。
JIUZHOU_STATES = ("雍州", "徐州", "青州", "豫州", "冀州", "兖州",
                  "梁州", "荆州", "扬州")


def _jiuzhou_week_key(now=None):
    """ISO 年周键（如 2026-W51），用于跨周清理本周锁死州。"""
    if now is None:
        dt = datetime.now()
    elif hasattr(now, "isocalendar"):
        dt = now
    else:
        dt = datetime.fromtimestamp(float(now))
    iso = dt.isocalendar()
    return "%04d-W%02d" % (iso[0], iso[1])


def _jiuzhou_week_state(state, now=None):
    data = state.data.setdefault("jiuzhou", {})
    week = _jiuzhou_week_key(now)
    if data.get("locked_week") != week:
        data["locked_week"] = week
        data["locked_states"] = []
        state.save()
    elif not isinstance(data.get("locked_states"), list):
        data["locked_states"] = []
    return data


def _jiuzhou_locked_states(state, now=None):
    if state is None:
        return []
    data = state.data.get("jiuzhou") or {}
    if data.get("locked_week") != _jiuzhou_week_key(now):
        return []
    return [s for s in (data.get("locked_states") or []) if s in JIUZHOU_STATES]


def _jiuzhou_record_locked(state, state_name, now=None):
    if state_name not in JIUZHOU_STATES:
        return []
    data = _jiuzhou_week_state(state, now)
    states = list(data.get("locked_states") or [])
    if state_name not in states:
        states.append(state_name)
    data["locked_states"] = states
    state.save()
    return states


def _jiuzhou_random_candidates(state=None, now=None):
    locked = set(_jiuzhou_locked_states(state, now))
    return [s for s in JIUZHOU_STATES if s not in locked]


def jiuzhou_random_pick(state=None, now=None):
    """从本周未锁死的州随机挑一个 → (州名, 「九州#N」)；全部锁死返回 None。"""
    pool = _jiuzhou_random_candidates(state, now)
    if not pool:
        return None
    picked = pool[random.randint(1, len(pool)) - 1]
    return picked, "九州#%d" % (JIUZHOU_STATES.index(picked) + 1)


def _jiuzhou_day_state(state, day=None):
    day = day or time.strftime("%Y-%m-%d")
    data = state.data.setdefault("jiuzhou", {})
    if data.get("day") != day:
        data.update(day=day, mode=None, halt=None, probes=0,
                    halt_day=None, halt_why=None, target=None, travel_at=0)
        state.save()
    try:
        week_now = datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        week_now = None
    _jiuzhou_week_state(state, week_now)
    return data


_JIUZHOU_STATE_RE = "|".join(JIUZHOU_STATES)
RE_JIUZHOU_LOCKED_STATE = re.compile(
    r"【?\s*(%s)\s*】?[^，。\n]{0,12}?已被占领锁死" % _JIUZHOU_STATE_RE)

# 群里指路指令：只认非常明确的写法，避免把游戏播报误当成指令——
#   · 数字形式必须带「九州#」/「打#」/「攻#」等前缀（「全服九州战场」榜单里的
#     「5冀州」没有 # 前缀，不会命中）；
#   · 州名形式必须带「打/攻/去/集火/集合/目标」前缀（状态里的「赶往【兖州】」、
#     说明文字「可前往雍州攻城」都不含这些动词前缀，不会命中）；
#   · 机器人自己发的是「九州进攻#a」「前往#雍州」，不含上述模式，不会把自己的
#     指令又读回来覆盖目标。
RE_JIUZHOU_TARGET_NO = re.compile(r"(?:九州|打|攻|去|集火|集合|目标)\s*#\s*(\d{1,2})")
RE_JIUZHOU_TARGET_NAME = re.compile(
    r"(?:打|攻|去|集火|集合|目标)\s*#?\s*(%s)" % _JIUZHOU_STATE_RE)

# 「我的九州」回复里的当前位置：赶往【X】/ 你在X / 位置:【X】。
RE_JIUZHOU_LOC = re.compile(r"[雍徐青豫冀兖梁荆扬]州")

# 重伤/阵亡：游戏回「你已重伤，请【前往#州名】前往其他州复活」，原地再发
# 「九州进攻」只会一直空刷，必须换州赶路才能复活。
RE_JIUZHOU_DOWN = re.compile(
    r"你已重伤|你已阵亡|前往其他州复活|状态[:：]\s*(?:阵亡|重伤)")

# 乱斗（用户 2026-11-22）：技能跟世界boss/争霸同一套 a/q/w/e，每轮轮流各打一次。
LUANDOU_SKILLS = ("a", "q", "w", "e")
RE_LUANDOU_STOP = re.compile(
    # 只在「确实没得打」时停：不能匹配「乱斗已开始/尚未开始/尚未结束」，
    # 否则开场那一秒的回执会把当天乱斗直接判死。
    r"(没有进行中的\s*乱斗|乱斗(?:已)?结束|乱斗不存在|"
    r"未报名|尚未报名|已被淘汰|你已阵亡|不在乱斗)"
)


def _luandou_priority_block(cfg, state, name):
    """乱斗时段（19:00 起）其他任务让路（用户 2026-11-28）。

    用户：「乱斗还是 19 点，其他任务先暂停，优先乱斗，一般 19:10 就结束了」。
    做法：luandou_a 的 window 命中期间，除乱斗自己的任务外一律 skip；乱斗
    routine 判到「没有进行中的乱斗/已淘汰」会写 state.luandou.halt，命中后
    立刻解除让路，不用等到 19:30 窗口结束。
    """
    if str(name or "").startswith("luandou"):
        return None
    day = time.strftime("%Y-%m-%d")
    d = (state.data.get("luandou") or {}) if state is not None else {}
    if d.get("halt") and d.get("day") == day:
        return None
    task = next((t for t in cfg.tasks if t.get("name") == "luandou_a"), None)
    if not task:
        return None
    # 页面把乱斗停用了就别让路了（状态里 enabled 覆盖优先于 config）
    ov = (state.task_cfg("luandou_a") or {}) if state is not None else {}
    if not bool(ov.get("enabled", task.get("enabled", True))):
        return None
    windows = task.get("window") or []
    span = in_time_spans(windows, datetime.now()) if windows else None
    if span:
        return "乱斗优先（%s），其他任务让路" % span
    return None


def _restore_chat_after_group_task(cfg, win, state, task_name, state_key):
    """任务散场/窗口结束后，把群从它的锁定群切回默认群。

    2026-12-13 从乱斗推广为通用：乱斗/擂台都锁百级群（group=部落常驻），散场后
    默认白名单里也含「部落常驻」，后续任务的 _ensure_chat 校验会命中、不再切走，
    群整夜卡在百级群。这里在「今天该任务已结束」（routine 写了 halt，或当前时间
    已过其窗口最晚结束时刻）时主动切回 default_target；只切一次（restored 记当天
    日期），成败都不每 tick 重试。当前已是默认群就直接标 restored 跳过。
    只在该任务今天真正跑过（state.<key>.day==今天）才生效，没打的日子不动群。
    """
    if state is None:
        return False
    day = time.strftime("%Y-%m-%d")
    d = state.data.get(state_key) or {}
    if d.get("day") != day or d.get("restored") == day:
        return False
    done = bool(d.get("halt"))
    if not done:
        task = next((t for t in cfg.tasks if t.get("name") == task_name), None)
        windows = (task or {}).get("window") or []
        now = datetime.now()
        last_end = None
        for w in windows:
            try:
                _s, e = str(w).split("-", 1)
                eh, em = (int(x) for x in e.split(":"))
            except Exception:
                continue
            end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
            if last_end is None or end_dt > last_end:
                last_end = end_dt
        if last_end is None or now < last_end:
            return False
    target = safety.default_target(cfg)
    cur = _GROUP_STATE.get("name") or ""
    if not target or (cur and target in cur):
        d["restored"] = day
        state.save()
        return False
    try:
        act.switch_chat(cfg, win, target)
        info = safety.verify_target(cfg, capture.title_crops(capture.capture(win), cfg),
                                    needles=[target])
        _GROUP_STATE.update(name=info.get("matched") or target, silent_since=time.time())
        ok, why = True, ""
    except Exception as exc:
        ok, why = False, str(exc)[:160]
    d["restored"] = day
    state.save()
    record(cfg, state_key, action="restore_chat", ok=ok, to=target, why=why)
    record_ledger(cfg, state_key, event="restore_chat", ok=ok, to=target, why=why)
    return ok


def _luandou_restore_chat_if_done(cfg, win, state):
    """乱斗散场/窗口结束后切回默认群（用户 2026-12-09）。"""
    return _restore_chat_after_group_task(cfg, win, state, "luandou_a", "luandou")


def _letai_restore_chat_if_done(cfg, win, state):
    """擂台未入选/已淘汰/窗口结束后切回默认群（用户 2026-12-13）。

    擂台锁百级群，散场（未入选 halt 或 20:30 窗口结束）后若停留百级群，
    后续任务 _ensure_chat 会命中白名单不再切走，群整夜卡住——与乱斗同坑。
    """
    return _restore_chat_after_group_task(cfg, win, state, "letai_a", "letai")


def _run_luandou(cfg, win, scale, state):
    """乱斗：19:00 开打，冷却好的技能连发（乱斗#a/q/w/e），散场立即停机。

    指令大全：乱斗#技能 随机攻击对手（阵法被动生效）。用户 2026-11-22：
    - 发技能不再一条一条等回复：先看共用技能冷却池（乱斗/世界boss/争霸共用，
      见 _skills_ready），池里还在冷却的跳过，剩下的连发出去，发完统一读一次
      回复判散场（不再靠「没回复」逐条等 10 秒超时）。
    - 发过的技能按 luandou.skill_cd_sec（默认 skills.cd_sec）记进共用池，
      世界boss/争霸也知道它还在冷却。
    回复出现「没有进行中的乱斗 / 未报名 / 已淘汰 / 已阵亡」当天立即停机，
    避免散场后还在空刷。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    day = time.strftime("%Y-%m-%d")
    data = state.data.setdefault("luandou", {})
    if data.get("day") != day:
        data.update(day=day, halt=None, rounds=0, last=None,
                    probe_passed=False, probe_at=0)
        state.save()
    if data.get("halt"):
        return {"status": "skipped", "why": "今日乱斗已停：%s" % data["halt"]}

    sec = cfg.luandou or {}
    skills = [str(s).strip().lower() for s in (sec.get("skills") or LUANDOU_SKILLS)]
    skills = [s for s in skills if s]
    if not skills:
        return {"status": "skipped", "why": "luandou.skills 没配技能"}

    ready, cooling = _skills_ready(state, cfg, skills)
    if not ready:
        left = min((sec_left for _, sec_left in cooling), default=0)
        return {"status": "skipped",
                "why": "技能都在共用冷却里（最快 %d 秒后可发）" % int(left or 0),
                "cooling": [k for k, _ in cooling]}

    # 2026-12-07 用户实测（好运气）：乱斗没开/已散场时照常连发 4 条，白刷一串
    # 「没有进行中的乱斗」。当天第一轮改成先发 1 条探路，确认还在进行再把剩余
    # 技能发完；探路命中散场回执就立即停下。
    probe = not data.get("probe_passed")
    pre = _pre_sky_block(cfg, win)
    if probe:
        first = ready[:1]
        sends = _burst_send(cfg, win, scale, ["乱斗#%s" % s for s in first])
        blob = _collect_burst_replies(cfg, win, pre, want=1, tail=3)
        hit = RE_LUANDOU_STOP.search(ocr.normalize(blob))
        if hit:
            why_txt = hit.group(1)
            first_at = float(data.get("probe_at") or 0)
            if not first_at:
                data["probe_at"] = first_at = time.time()
            # 开赛可能晚几十秒：5 分钟内遇到「没有进行中的乱斗」只当未开始，
            # 下一轮再用单条探路，不写 halt 把一整天判死。
            if "没有进行中的乱斗" in why_txt and time.time() - first_at < 300:
                state.save()
                record(cfg, "luandou", action="retry", why=why_txt,
                       reply=(blob or "")[:160])
                return {"status": "skipped",
                        "why": "乱斗尚未开始（%s），5 分钟内继续探路" % why_txt}
            data["halt"] = why_txt
            # 写 task_halt 让 due() 当天不再派发 luandou_a，否则散场后仍在窗口内，
            # 下一轮仍 due，_execute_task 的 _ensure_chat 会把它切回百级群，
            # 把刚切回默认群的操作冲掉（用户 2026-12-10 乱斗打完不切回默认群）
            state.data.setdefault("task_halt", {})["luandou_a"] = day
            state.save()
            _mark_skill_cd(state, cfg, first, kind="luandou")
            fired = [{"skill": first[0], "ok": sends[0]["ok"]}]
            record(cfg, "luandou", action="halt", why=why_txt,
                   fired=fired, reply=(blob or "")[:200])
            record_ledger(cfg, "luandou", event="halt", why=why_txt,
                          cmds=["乱斗#%s" % s for s in first],
                          reply=(blob or "")[:200])
            # 散场立即切回默认群，不让百级群占着后续任务（用户 2026-12-09）
            try:
                _luandou_restore_chat_if_done(cfg, win, state)
            except Exception:
                pass
            return {"status": "halted", "fired": fired,
                    "why": "回复「%s」，今日乱斗停止（散场/未报名/已淘汰）" % why_txt}
        rest = ready[1:]
        cmds = ["乱斗#%s" % s for s in ready]
        if rest:
            pre2 = _pre_sky_block(cfg, win)
            sends += _burst_send(cfg, win, scale, ["乱斗#%s" % s for s in rest])
            blob = (blob or "") + "\n" + (_collect_burst_replies(
                cfg, win, pre2, want=len(rest), tail=3) or "")
        data["probe_passed"] = True
    else:
        cmds = ["乱斗#%s" % s for s in ready]
        sends = _burst_send(cfg, win, scale, cmds)
        blob = _collect_burst_replies(cfg, win, pre, want=len(cmds), tail=3)
    _mark_skill_cd(state, cfg, ready, kind="luandou")
    fired = [{"skill": s, "ok": snd["ok"]} for s, snd in zip(ready, sends)]

    hit = RE_LUANDOU_STOP.search(ocr.normalize(blob))
    if hit:
        data["halt"] = hit.group(1)
        # 写 task_halt 让 due() 当天不再派发 luandou_a，避免散场后被切回百级群
        state.data.setdefault("task_halt", {})["luandou_a"] = day
        state.save()
        record(cfg, "luandou", action="halt", why=hit.group(1),
               fired=fired, reply=blob[:200])
        record_ledger(cfg, "luandou", event="halt", why=hit.group(1),
                      cmds=cmds, reply=blob[:200])
        # 散场立即切回默认群，不让百级群占着后续任务（用户 2026-12-09）
        try:
            _luandou_restore_chat_if_done(cfg, win, state)
        except Exception:
            pass
        return {"status": "halted", "fired": fired,
                "why": "回复「%s」，今日乱斗停止（散场/未报名/已淘汰）" % hit.group(1)}

    data["rounds"] = int(data.get("rounds") or 0) + 1
    data["last"] = time.time()
    state.save()
    record(cfg, "luandou", action="fire", fired=fired,
           cooling=[k for k, _ in cooling], round=data["rounds"], reply=blob[:200])
    record_ledger(cfg, "luandou", event="fire", round=data["rounds"],
                  fired=[f["skill"] for f in fired], cooling=[k for k, _ in cooling])
    if not any(f["ok"] for f in fired):
        return {"status": "failed", "why": "技能连发一条都没发出去（输入框校验失败）"}
    return {"status": "sent", "fired": fired,
            "cooling": [k for k, _ in cooling],
            "why": "已连发 %s" % "、".join(cmds)}


# ---- 宗门联赛·域外邪族（用户 2026-12-16：四个技能都能发）----
# 旧配置是一条纯指令任务，每 150 秒只发「邪族#a」；用户实测邪族支持 a/q/w/e，
# 改成与乱斗同款连发：一轮把四条技能都打出去，每发一条都是独立伤害。
XIEZU_SKILLS = ("a", "q", "w", "e")
XIEZU_STOP_WORDS = ("邪族已结束", "邪族活动结束", "已消灭", "已阵亡", "被击败")


def _run_xiezu(cfg, win, scale, state, task=None):
    """域外邪族进攻：一轮连发 邪族#a/q/w/e，散场当天停机。

    - 当天第一轮先单发「邪族#a」探路：活动没开/已结束只白刷一条，不会连刷四条
      （乱斗 2026-12-07 的教训）；确认还在再补 q/w/e。
    - 后续每轮直接四条连发，发完统一读一次回复判散场。
    - 命中 halt_on（默认 XIEZU_STOP_WORDS）→ 记 state.xiezu.halt + task_halt，
      due() 当天不再派发，不刷到窗口末尾。
    - 邪族技能冷却约 60 秒，任务 interval_sec=150 大于冷却，不会白发。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    day = time.strftime("%Y-%m-%d")
    name = (task or {}).get("name") or "xiezu_a"
    d = state.data.setdefault("xiezu", {})
    if d.get("day") != day:
        d.update(day=day, halt=None, rounds=0, probe_passed=False, last=None)
        state.save()
    if d.get("halt"):
        return {"status": "skipped", "why": "今日邪族已停：%s" % d["halt"]}

    halt_words = (task or {}).get("halt_on") or XIEZU_STOP_WORDS

    def halted(blob):
        text = ocr.normalize(blob or "")
        for word in halt_words:
            if word in text:
                return word
        return None

    def stop(reason, fired, cmds, blob):
        d["halt"] = reason
        state.data.setdefault("task_halt", {})[name] = day
        state.save()
        record(cfg, "xiezu", action="halt", why=reason, fired=fired,
               reply=(blob or "")[:200])
        record_ledger(cfg, "xiezu", event="halt", why=reason, cmds=cmds,
                      reply=(blob or "")[:160])
        return {"status": "halted", "fired": fired,
                "why": "回复「%s」，今日邪族停止" % reason}

    cmds, fired = [], []
    if not d.get("probe_passed"):
        pre = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale, ["邪族#a"])
        cmds.append("邪族#a")
        fired.append({"skill": "a", "ok": sends[0]["ok"] if sends else False})
        blob = _collect_burst_replies(cfg, win, pre, want=1, tail=3)
        hit = halted(blob)
        if hit:
            return stop(hit, fired, cmds, blob)
        rest = list(XIEZU_SKILLS[1:])
        pre2 = _pre_sky_block(cfg, win)
        sends2 = _burst_send(cfg, win, scale, ["邪族#%s" % s for s in rest])
        blob = (blob or "") + "\n" + (_collect_burst_replies(
            cfg, win, pre2, want=len(rest), tail=3) or "")
        cmds += ["邪族#%s" % s for s in rest]
        fired += [{"skill": s, "ok": snd["ok"]}
                  for s, snd in zip(rest, sends2 or [])]
        d["probe_passed"] = True
    else:
        pre = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale,
                            ["邪族#%s" % s for s in XIEZU_SKILLS])
        cmds = ["邪族#%s" % s for s in XIEZU_SKILLS]
        blob = _collect_burst_replies(cfg, win, pre, want=len(cmds), tail=3)
        fired = [{"skill": s, "ok": snd["ok"]}
                 for s, snd in zip(XIEZU_SKILLS, sends or [])]

    hit = halted(blob)
    if hit:
        return stop(hit, fired, cmds, blob)

    d["rounds"] = int(d.get("rounds") or 0) + 1
    d["last"] = time.time()
    state.save()
    record(cfg, "xiezu", action="fire", fired=fired, round=d["rounds"],
           reply=(blob or "")[:200])
    record_ledger(cfg, "xiezu", event="fire", round=d["rounds"],
                  fired=[f["skill"] for f in fired])
    if not any(f["ok"] for f in fired):
        return {"status": "failed", "why": "技能一条都没发出去（输入框校验失败）"}
    return {"status": "sent", "fired": fired,
            "why": "已连发 %s" % "、".join(cmds)}


# ---- 擂台赛（用户 2026-11-29）----
# 官方指令：报名#擂台赛（周日 00:00~19:50，需全服排位前200，不可退出）；
# 擂台#a/q/w/e 进攻窗口内随机攻击对方存活队员（阵亡不可攻，技能 CD 独立，
# 时长同原技能）；擂台技能 查看冷却；擂台战况 / 擂台赛#N 查询（CD 10 秒）。
# 设计：报名/进攻/查询拆成三个 routine；技能 CD 用擂台独立本地池（不进共用池、
# 不写争霸面板），窗口与群由任务配置控制（20:00 起每轮 8 分钟、百级群、周日 weekday=6）。
RE_LETAI_STOP = re.compile(
    r"(没有进行中的擂台|擂台(?:赛)?(?:已|尚未)结束|未报名|尚未报名|未入选|"
    r"已被淘汰|你已阵亡|不在擂台|擂台赛未开始|尚未开赛|报名已截止)")
RE_LETAI_NOT_WINDOW = re.compile(r"(非进攻窗口|不在进攻窗口|休整期)")
RE_LETAI_NEXT_WINDOW = re.compile(r"下一轮进攻窗口约\s*(\d+)\s*秒后开启")


def _run_letai_signup(cfg, win, scale, state, task=None):
    """报名擂台赛：发「报名#擂台赛」，读回执记台账（周日窗口由任务配置控制）。"""
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    day = time.strftime("%Y-%m-%d")
    d = state.data.setdefault("letai", {})
    if d.get("day") != day:
        d.update(day=day, signed=False, halt=None, rounds=0, last=None)
    if d.get("signed"):
        return {"status": "skipped", "why": "今日已报名擂台赛（不可退出，不重复报）"}
    blob = _query_reply(cfg, win, scale, "报名#擂台赛",
                        accept=lambda b: any(k in b for k in
                            ("擂台", "报名", "成功", "排位", "名额", "截止")),
                        timeout=15, changed=False)
    d["signed"] = True
    if blob and any(k in blob for k in ("排位", "前200", "名额已满", "报名已截止")):
        d["halt"] = "报名未成功：%s" % blob[:60]
    state.save()
    record(cfg, "letai", action="signup", reply=(blob or "读不出")[:160])
    record_ledger(cfg, "letai", event="signup", reply=(blob or "读不出")[:160])
    return {"status": "sent", "reply": (blob or "读不出")[:160],
            "why": "已发报名#擂台赛%s" % ("（回执：%s）" % blob[:40] if blob else "（回执读不出）")}


def _run_letai(cfg, win, scale, state, task=None):
    """擂台进攻：窗口内查「擂台技能」面板做门禁，连发 擂台#a/q/w/e。

    - 面板读不出 → 本轮跳过（不盲发、不对错群刷屏）；
    - 面板/技能回复出现散场关键词（未报名/已淘汰/阵亡/已结束）→ 当天 halt；
    - 擂台技能 CD 独立：读面板 cd:HH:MM:SS 判断就绪（复用争霸技能锚点），
      读不出单个技能 cd 时按配置 skills 全发；不写共用池、不影响争霸面板。
    - 每 %d 分钟一轮由任务 interval_sec 控制（技能 CD 时长同原技能）。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    # 休整期写入的到点重排只消费一次，避免过期时间戳让后续每 tick 都触发。
    tname = (task or {}).get("name")
    if tname:
        state.data.setdefault("tasks", {}).setdefault(tname, {}).pop("next_fire_at", None)
    day = time.strftime("%Y-%m-%d")
    d = state.data.setdefault("letai", {})
    if d.get("day") != day:
        d.update(day=day, signed=False, halt=None, rounds=0, last=None)
        state.save()
    if d.get("halt"):
        return {"status": "skipped", "why": "今日擂台已停：%s" % d["halt"]}

    sec = cfg.letai or {}
    skills = [str(s).strip().lower() for s in (sec.get("skills") or LUANDOU_SKILLS)]
    skills = [s for s in skills if s]
    if not skills:
        return {"status": "skipped", "why": "letai.skills 没配技能"}

    panel = _query_reply(cfg, win, scale, "擂台技能",
                         accept=lambda b: any(k in b for k in
                             ("擂台", "技能", "冷却", "可用", "cd", "CD")),
                         timeout=20, changed=False)
    if not panel:
        record_ledger(cfg, "letai", event="panel_unreadable")
        return {"status": "skipped", "why": "擂台技能面板读不出，跳过本轮"}
    if RE_LETAI_STOP.search(panel):
        hit = RE_LETAI_STOP.search(panel).group(1)
        d["halt"] = hit
        state.save()
        record(cfg, "letai", action="halt", why=hit, reply=panel[:160])
        record_ledger(cfg, "letai", event="halt", why=hit, reply=panel[:160])
        return {"status": "halted", "why": "擂台面板「%s」，今日停止" % hit}

    # 面板 CD 解析：锚点与争霸技能同（神威/天帝/神恩/天道=a/q/w/e）。
    # 有读到就绪技能就只发就绪的；一个都没读出（面板格式不同）则按配置全发。
    ready_map, _ = parse_zhengba_board(panel, time.time())
    ready_keys = [s for s in skills if ready_map.get(s)]
    fire = ready_keys or skills

    cmds = ["擂台#%s" % s for s in fire]
    pre = _pre_sky_block(cfg, win)
    sends = _burst_send(cfg, win, scale, cmds)
    hit_blob = _collect_burst_replies(cfg, win, pre, want=len(cmds),
                                      accept=lambda b: any(k in b for k in
                                          ("擂台", "淘汰", "阵亡", "进攻窗口", "休整期")))
    fired = [{"skill": s, "ok": snd["ok"]} for s, snd in zip(fire, sends)]

    # 20:00 前或两轮之间被拒只是本轮暂停，不是淘汰/散场，更不能锁死当天。
    if hit_blob and RE_LETAI_NOT_WINDOW.search(hit_blob):
        wait = 0
        nxt = RE_LETAI_NEXT_WINDOW.search(hit_blob)
        if nxt:
            wait = int(nxt.group(1)) + 2  # 留 2 秒越过开窗边界
        if wait and tname:
            state.data.setdefault("tasks", {}).setdefault(tname)["next_fire_at"] = time.time() + wait
            state.save()
        record(cfg, "letai", action="not_window", fired=fired, wait=wait, reply=hit_blob[:200])
        record_ledger(cfg, "letai", event="not_window", wait=wait, reply=hit_blob[:160])
        return {"status": "skipped", "fired": fired, "wait": wait,
                "why": "当前非擂台进攻窗口，本轮暂停%s" % ("，%d 秒后重试" % wait if wait else "")}

    stop = RE_LETAI_STOP.search(hit_blob) if hit_blob else None
    if stop:
        d["halt"] = stop.group(1)
        state.save()
        record(cfg, "letai", action="halt", why=stop.group(1), fired=fired,
               reply=hit_blob[:200])
        record_ledger(cfg, "letai", event="halt", why=stop.group(1),
                      fired=fired, reply=hit_blob[:160])
        return {"status": "halted", "fired": fired,
                "why": "技能回复「%s」，今日擂台停止" % stop.group(1)}

    d["rounds"] = int(d.get("rounds") or 0) + 1
    d["last"] = time.time()
    state.save()
    record(cfg, "letai", action="fire", fired=fired, ready=ready_keys,
           round=d["rounds"], reply=hit_blob[:200])
    record_ledger(cfg, "letai", event="fire", round=d["rounds"],
                  fired=[f["skill"] for f in fired], reply=hit_blob[:160])
    if not any(f["ok"] for f in fired):
        return {"status": "failed", "why": "擂台技能一条都没发出去（输入框校验失败）"}
    return {"status": "sent", "fired": fired, "ready": ready_keys,
            "why": "已连发 %s（擂台独立 CD，每 %d 分钟一轮）"
                   % ("、".join(cmds), max(1, int((task or {}).get("interval_sec") or 300) // 60))}


def _run_letai_status(cfg, win, scale, state):
    """擂台战况/对阵查询：查「擂台战况」「擂台赛」记台账，不主动打。

    同群查询 CD 10 秒 → 两条之间等 11 秒；任务间隔由配置控制（默认 5 分钟）。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    out = []
    cmds = ("擂台战况", "擂台赛")
    for i, cmd in enumerate(cmds):
        blob = _query_reply(cfg, win, scale, cmd,
                            accept=lambda b: any(k in b for k in
                                ("擂台", "血量", "对手", "对阵", "报名", "队伍", "剩余")),
                            timeout=15, changed=False)
        out.append({"cmd": cmd, "reply": (blob or "读不出")[:160]})
        record(cfg, "letai_status", cmd=cmd, reply=(blob or "读不出")[:200])
        record_ledger(cfg, "letai", event="status", cmd=cmd,
                      reply=(blob or "读不出")[:160])
        stop = RE_LETAI_STOP.search(blob) if blob else None
        if stop:
            # 战况明确未入选/未报名/淘汰时，当天不再空发擂台技能。
            d = state.data.setdefault("letai", {})
            d["day"] = time.strftime("%Y-%m-%d")
            d["halt"] = stop.group(1)
            state.save()
            record(cfg, "letai", action="halt", why=stop.group(1), reply=blob[:160])
            record_ledger(cfg, "letai", event="halt", why=stop.group(1), reply=blob[:160])
            break
        if i < len(cmds) - 1:
            time.sleep(11)  # 官方同群查询 CD 10 秒，两条之间等一次
    return {"status": "sent", "queries": out,
            "why": "查擂台战况/对阵：%s"
                   % "、".join("%s(%s)" % (q["cmd"], "读出" if q["reply"] != "读不出" else "读不出")
                               for q in out)}


def parse_jiuzhou_mode(blob):
    """「我的九州」回复 → attack / defend / siege。

    指令大全：九州进攻#a 打外宗守军/城防，九州防守#a 是本宗已占州郡的驻守，
    九州攻城#a 直接扣城防。只有明确出现「驻守 / 防守中 / 本宗已占领 /
    本宗请用九州防守 / 本宗请用九州攻城」才改判，单纯出现「防守」「攻城」二字
    不算（说明文字里常有），「本宗尚未占领」「本宗占州时」也不会命中。
    读不出或两可时按 attack——多数情况是去攻别人的州，且 send 后还有
    「本宗请用【九州防守】/【九州攻城】」自纠正兜底。
    """
    b = ocr.normalize(blob or "")
    if not b:
        return "attack"
    if RE_JIUZHOU_DEFEND.search(b):
        return "defend"
    if RE_JIUZHOU_SIEGE.search(b):
        return "siege"
    return "attack"


def parse_jiuzhou_target(text):
    """从群聊文本里解析「九州#5」「打冀州」这类指路指令 → 州名；没有返回 None。

    取文本里位置最靠后的一条匹配（OCR 可视区从上到下 = 从旧到新，最靠后即最新
    一条指令），后发的指令覆盖先发的。详见 RE_JIUZHOU_TARGET_NO / _NAME 的注释。
    """
    b = ocr.normalize(text or "")
    if not b:
        return None
    best = None  # (start_index, state)
    for m in RE_JIUZHOU_TARGET_NO.finditer(b):
        n = int(m.group(1))
        if 1 <= n <= len(JIUZHOU_STATES):
            best = (m.start(), JIUZHOU_STATES[n - 1])
    for m in RE_JIUZHOU_TARGET_NAME.finditer(b):
        best = (m.start(), m.group(1))
    return best[1] if best else None


def parse_jiuzhou_location(blob):
    """「我的九州」回复 → (当前所在/赶往的州名, 是否仍在赶路)。读不到州返回 None。"""
    b = ocr.normalize(blob or "")
    traveling = ("赶往" in b) or ("预计到达" in b) or ("正在路上" in b)
    m = RE_JIUZHOU_LOC.search(b)
    return (m.group(0) if m else None, traveling)


def parse_jiuzhou_locked(blob):
    """从「【冀州】本周已被占领锁死，请前往其他州」提取锁死州名；没有返回 None。"""
    b = ocr.normalize(blob or "")
    if not b or "锁死" not in b:
        return None
    m = RE_JIUZHOU_LOCKED_STATE.search(b)
    if m:
        return m.group(1)
    if "已被占领锁死" in b or "本周已被占领" in b:
        m2 = RE_JIUZHOU_LOC.search(b)
        if m2:
            return m2.group(0)
    return None


def _jiuzhou_travel_accept(cfg):
    """「前往#州」/「九州#N」的直接回执：赶路出发或本周锁死。"""
    def _acc(b):
        nb = ocr.normalize(b or "")
        if any(k in nb for k in ("本周已被占领锁死", "已被占领锁死", "请前往其他州",
                                 "九州出发", "目的地")):
            return True
        mention = "@" + counter_instance(cfg)
        return bool(mention) and mention in nb and "锁死" in nb
    return _acc


def _jiuzhou_travel_started(blob, target):
    b = ocr.normalize(blob or "")
    return target in b and any(k in b for k in ("九州出发", "目的地", "预计", "赶往"))


def _jiuzhou_handle_locked(cfg, win, scale, state, locked, why="", now=None):
    """记录本周锁死州、清空失效目标，并从剩余州立即随机改派。返回 (新州名, 回执)。"""
    day = (now.strftime("%Y-%m-%d") if hasattr(now, "strftime")
           else time.strftime("%Y-%m-%d"))
    data = _jiuzhou_day_state(state, day)
    states = _jiuzhou_record_locked(state, locked, now)
    data["target"] = None
    data["travel_at"] = 0
    state.save()
    record(cfg, "jiuzhou", action="locked", state=locked, locked=states, why=why)
    record_ledger(cfg, "jiuzhou", event="locked", state=locked, locked=states, why=why)
    for _ in range(len(JIUZHOU_STATES)):
        pick = jiuzhou_random_pick(state, now)
        if not pick:
            record(cfg, "jiuzhou", action="all_locked", locked=states, why=why)
            record_ledger(cfg, "jiuzhou", event="all_locked", locked=states, why=why)
            return None, ""
        target, cmd = pick
        try:
            reply = _query_reply(cfg, win, scale, cmd,
                                 accept=_jiuzhou_travel_accept(cfg),
                                 timeout=15, changed=False, attempts=1)
        except act.ActError as exc:
            record(cfg, "jiuzhou", action="directive_failed", command=cmd,
                   reason=str(exc), why=why)
            record_ledger(cfg, "jiuzhou", event="directive_failed", cmd=cmd,
                          reason=str(exc), why=why)
            return None, ""
        again = parse_jiuzhou_locked(reply)
        if again:
            states = _jiuzhou_record_locked(state, again, now)
            data["target"] = None
            state.save()
            record(cfg, "jiuzhou", action="locked", state=again, locked=states,
                   why="改派再次锁死")
            record_ledger(cfg, "jiuzhou", event="locked", state=again,
                          locked=states, reply=(reply or "")[:200])
            continue
        data = _jiuzhou_day_state(state, day)
        data["target"] = target
        data["travel_at"] = 0
        state.save()
        record(cfg, "jiuzhou", action="directive", command=cmd, target=target,
               why="锁死改派")
        record_ledger(cfg, "jiuzhou", event="directive", cmd=cmd,
                      target=target, why="锁死改派")
        return target, reply or ""
    return None, ""


def _visible_chat_text(cfg, win):
    """当前群可视区的 OCR 文本（被动读，不发指令）。任何异常都返回空串。

    注意 ocr.recognize 返回的是 Line 列表，不是字符串；必须逐行取 .text 再拼接，
    否则把列表丢给 ocr.normalize 会在 unicodedata.normalize 处崩（2026-12-04 实测）。
    """
    try:
        lines = ocr.recognize(
            capture.crop_ratio(capture.capture(win), cfg.region("messages")))
        return "".join(getattr(l, "text", "") or "" for l in (lines or []))
    except Exception:
        return ""


def _jiuzhou_travel_to(cfg, win, scale, state, data, target, why=""):
    """发「前往#<target>」赶路，轮询「我的九州」直到抵达或超时。返回是否抵达。

    节流：45 秒内不重发同方向赶路（赶路 ETA 约 2 分钟，每 150s tick 重发会刷屏）。
    轮询最多 90 秒；没抵达就交给下一 tick 继续等，不在赶路途中发进攻。
    若收到「【X】本周已被占领锁死」：记录 X、清空旧目标，立即从剩余州重新随机
    并改派过去。
    """
    now = time.time()
    if now - float(data.get("travel_at") or 0) < 45:
        return False
    for _attempt in range(len(JIUZHOU_STATES)):
        cmd = "前往#%s" % target
        reply = _query_reply(
            cfg, win, scale, cmd,
            accept=_jiuzhou_travel_accept(cfg), timeout=15,
            changed=False, attempts=1)
        data = _jiuzhou_day_state(state)
        data["travel_at"] = time.time()
        state.save()
        record(cfg, "jiuzhou", action="travel", target=target, why=why,
               ok=True, reply=(reply or "")[:120])
        record_ledger(cfg, "jiuzhou", event="travel", target=target, why=why,
                      ok=True, reply=(reply or "")[:200])
        locked = parse_jiuzhou_locked(reply)
        if not locked:
            break
        new_target, new_reply = _jiuzhou_handle_locked(
            cfg, win, scale, state, locked, why=why or "赶路")
        if not new_target:
            return False
        target = new_target
        if _jiuzhou_travel_started(new_reply, target):
            break
    else:
        return False
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(12)
        blob = _query_reply(
            cfg, win, scale, "我的九州",
            accept=_jiuzhou_accept(cfg, probe=True), timeout=15, changed=False)
        loc, traveling = parse_jiuzhou_location(blob)
        if loc == target and not traveling:
            return True
        # 赶往目标中 / 还没读到位置 → 继续等；读到别的州说明被拒或路线没改，
        # 也再等一轮看会不会刷新，超过 deadline 交给下一 tick。
    return False


def _jiuzhou_accept(cfg, probe=False):
    """九州回执 accept：只认真正属于九州的回执。

    仅 @ 到我还不够——秘境赶路/遭遇战播报也都 @ 本机（2026-12-04 实测攻击回执被
    「秘境移动中 万妖古域…」顶替），会让重伤检测失效。所以：
      · probe：必须 @ 我 且 含 九州/位置/赶往/九州战场/个人今九州；
      · attack：含 攻城伤害/杀敌人数/阵亡次数/你已重伤/你已阵亡/九州进攻仅/九州
        防守/九州攻城 等强信号，或（@ 我 且 含「九州」）。
    秘境播报（@ 我但无九州信号）、他人全服榜单（@ 别人，含九州但非 @ 我）一律拒收。
    """
    mention = "@" + counter_instance(cfg)
    strong = ("攻城伤害", "杀敌人数", "阵亡次数", "你已重伤", "你已阵亡",
              "九州进攻仅", "九州防守仅", "九州攻城仅", "九州防守", "九州攻城")
    if probe:
        def _acc(b):
            if not (mention and mention in b):
                return False
            return any(k in b for k in ("九州", "位置", "赶往", "九州战场", "个人今九州"))
        return _acc

    def _acc(b):
        if any(k in b for k in strong):
            return True
        return bool(mention) and mention in b and "九州" in b
    return _acc


def _run_jiuzhou(cfg, win, scale, state, task=None):
    """九州战场（用户 2026-11-22：先查「我的九州」再决定攻/守）。

    指令大全：九州进攻#a 外宗优先打守军、守军清空再打城防；九州防守#a 是本宗
    已占州郡的驻扎守军。当日首轮发「我的九州」判定 mode 存 state，之后复用；
    发送后若游戏回「本宗请用【九州防守】」，立刻切防守重发一次（误判自纠正，
    防整晚白打）。jiuzhou.mode 写死 attack / defend 可跳过探测。

    2026-12-04 用户：群里指挥说去哪就去哪（如「九州#5」）。每轮先被动扫一遍群里
    可见消息，解析到指路指令就改去那个州——发「前往#<州>」赶路，等「我的九州」
    显示抵达后才发进攻；没抵达就这轮先不打，下轮继续。重伤/阵亡时游戏回「请前往
    其他州复活」，也按目标州（没指令则用 jiuzhou.revive_state，默认雍州）赶路复活。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    sec = cfg.jiuzhou or {}
    forced = str(sec.get("mode") or "auto").lower()
    day = time.strftime("%Y-%m-%d")
    data = _jiuzhou_day_state(state, day)

    if data.get("halt_day") == day:
        return {"status": "skipped",
                "why": "今日九州已停：%s" % (data.get("halt_why") or "未开放")}

    # 群里指路：被动扫一遍当前群可见消息，「九州#5」「打冀州」这类指令改目标州。
    # 没有新指令就沿用 data.target（上次的目标），读不到也不强行赶路，保持原行为。
    directive = parse_jiuzhou_target(_visible_chat_text(cfg, win))
    if directive and directive in _jiuzhou_locked_states(state):
        new_target, _reply = _jiuzhou_handle_locked(
            cfg, win, scale, state, directive, why="人工指路命中本周锁死州")
        directive = new_target
        data = _jiuzhou_day_state(state, day)
    if directive and directive != data.get("target"):
        data["target"] = directive
        data["travel_at"] = 0          # 换目标立即允许重发赶路
        state.save()
        record(cfg, "jiuzhou", action="target", target=directive)
        record_ledger(cfg, "jiuzhou", event="target", target=directive)
    target = data.get("target")
    if not target and not _jiuzhou_random_candidates(state):
        return {"status": "skipped", "why": "本周九州已全部锁死，暂停九州进攻"}
    revive_state = sec.get("revive_state") or "雍州"

    mode = forced if forced in JIUZHOU_CMD else data.get("mode")
    blob = None
    if mode not in JIUZHOU_CMD:
        blob = _query_reply(
            cfg, win, scale, "我的九州",
            accept=_jiuzhou_accept(cfg, probe=True),
            timeout=20, changed=False,
        )
        mode = parse_jiuzhou_mode(blob)
        data["mode"] = mode
        data["probes"] = int(data.get("probes") or 0) + 1
        state.save()
        record(cfg, "jiuzhou", action="probe", mode=mode, blob=(blob or "")[:160])
        record_ledger(cfg, "jiuzhou", event="probe", mode=mode, probe=data["probes"],
                      blob=(blob or "")[:300])

    cmd = JIUZHOU_CMD[mode]

    # 目标州：不在目标州就先「前往#<目标>」赶路，轮询到抵达才进攻；正在赶往目标
    # 途中这轮先不打。读不到位置（OCR 失败）不贸然赶路，交给下面进攻回执判断。
    if target:
        if blob is None:
            blob = _query_reply(
                cfg, win, scale, "我的九州",
                accept=_jiuzhou_accept(cfg, probe=True), timeout=15, changed=False)
        loc, traveling = parse_jiuzhou_location(blob)
        not_entered = bool(blob) and bool(
            RE_JIUZHOU_NOT_ENTERED.search(ocr.normalize(blob)))
        down = bool(blob) and RE_JIUZHOU_DOWN.search(ocr.normalize(blob))
        if not_entered:
            # 未入场时「我的九州」没有【州名】，parse_jiuzhou_location 返回 None；
            # 必须主动补「前往#目标州」，否则后面发进攻只会空刷整晚。
            if jiuzhou_travel_open():
                if not _jiuzhou_travel_to(cfg, win, scale, state, data, target,
                                          why="未入场补赶路"):
                    target = data.get("target")
                    if not target:
                        return {"status": "skipped", "why": "本周九州已全部锁死，暂停九州进攻"}
                    return {"status": "traveling", "target": target,
                            "why": "未入场，正在前往#%s" % target}
            else:
                record(cfg, "jiuzhou", action="not_entered", target=target,
                       why="未入场且已过赶路时段")
                record_ledger(cfg, "jiuzhou", event="not_entered", target=target,
                              reply=(blob or "")[:200])
                return {"status": "skipped", "target": target,
                        "why": "未入场且已过赶路时段(20:00~20:30)，本轮不发进攻"}
        elif down:
            if not _jiuzhou_travel_to(cfg, win, scale, state, data, target,
                                      why="重伤复活"):
                target = data.get("target")
                if not target:
                    return {"status": "skipped", "why": "本周九州已全部锁死，暂停九州进攻"}
                return {"status": "traveling", "target": target,
                        "why": "你已重伤，正在前往#%s复活" % target}
        elif loc and loc != target:
            if not _jiuzhou_travel_to(cfg, win, scale, state, data, target,
                                      why="转场至目标州"):
                target = data.get("target")
                if not target:
                    return {"status": "skipped", "why": "本周九州已全部锁死，暂停九州进攻"}
                return {"status": "traveling", "target": target,
                        "why": "正在前往#%s，抵达后再进攻" % target}
        elif traveling and loc == target:
            return {"status": "traveling", "target": target,
                    "why": "正在赶往#%s，抵达后再进攻" % target}

    # 只认真正属于九州的回执：秘境镇魂之战/技能面板会同时刷屏，accept 放宽成
    # True 会把别人的战斗播报当成九州回复（2026-11-27 实测读到「我的技能」「镇魂
    # 之战胜利」），后面既判不了未开放，也把假回复记进台账。
    reply = _query_reply(
        cfg, win, scale, cmd,
        accept=_jiuzhou_accept(cfg), timeout=15, attempts=1)

    # 窗口内也回「仅周五 20:00~21:00 开放」→ 该号本周没资格，当日停手
    if reply and RE_JIUZHOU_CLOSED.search(ocr.normalize(reply)):
        data["halt_day"] = day
        data["halt_why"] = (reply or "").strip().replace("\n", " ")[:40]
        state.save()
        record(cfg, "jiuzhou", action="closed", reply=(reply or "")[:120])
        record_ledger(cfg, "jiuzhou", event="closed", cmd=cmd, mode=mode,
                      reply=(reply or "")[:200])
        return {"status": "skipped", "command": cmd,
                "why": "九州未开放（%s），今日不再发" % data["halt_why"]}

    # 进攻回执显示重伤/阵亡 → 原地再发进攻只会空刷，按目标州（没指令则用
    # jiuzhou.revive_state，默认雍州）赶路换州复活，下一轮再进攻。
    if reply and RE_JIUZHOU_DOWN.search(ocr.normalize(reply)):
        dst = target or revive_state
        _jiuzhou_travel_to(cfg, win, scale, state, data, dst,
                           why="进攻回执重伤，换州复活")
        record_ledger(cfg, "jiuzhou", event="revive", target=dst,
                      reply=(reply or "")[:200])
        return {"status": "revived", "target": dst, "command": cmd,
                "reply": (reply or "")[:120],
                "why": "你已重伤/阵亡，已前往#%s复活" % dst}

    # 误判自纠正：游戏明确提示「请用【九州防守】/【九州攻城】」就立刻改发一次
    hinted = None
    if reply and mode != "defend" and "九州防守" in reply and \
            re.search(r"(请用|改用).{0,8}九州防守", ocr.normalize(reply)):
        hinted = "defend"
    elif reply and mode != "siege" and RE_JIUZHOU_SIEGE.search(ocr.normalize(reply)):
        hinted = "siege"
    if hinted:
        data["mode"] = hinted
        state.save()
        record(cfg, "jiuzhou", action="switch", why="回复提示改用%s" % hinted,
               reply=reply[:120])
        record_ledger(cfg, "jiuzhou", event="switch", cmd=cmd, to=hinted,
                      reply=reply[:200])
        cmd = JIUZHOU_CMD[hinted]
        reply = _query_reply(cfg, win, scale, cmd, accept=lambda b: True,
                             timeout=15, attempts=1)
        record_ledger(cfg, "jiuzhou", event="attack", mode=hinted, cmd=cmd,
                      reply=(reply or "")[:200], switched=True)
        return {"status": "sent", "command": cmd, "mode": hinted,
                "switched": True, "reply": (reply or "")[:120]}

    record_ledger(cfg, "jiuzhou", event="attack", mode=mode, cmd=cmd,
                  reply=(reply or "")[:200])
    return {"status": "sent", "command": cmd, "mode": mode,
            "reply": (reply or "")[:120]}


def exchange_zhaixing_token(cfg, win, scale, sec, ledger, day,
                            ex_cmd=None, bag_cmd=None, source="tower"):
    """两段式兑换摘星令（用户 2026-11-27 实测）：兑换#1 → 确认兑换 → 复核背包。

    只发「兑换#1」时游戏只弹一句确认提示、不会到账，必须再发「确认兑换」；
    发完重查背包张数，读到 >0 才算兑换成功（返回值 tokens 供调用方决定要不要
    接着进场）。确认指令也命中 forbidden，只在本 routine 内部构造发送。
    """
    ex_cmd = ex_cmd or sec.get("exchange_cmd") or "兑换#1"
    confirm_cmd = sec.get("exchange_confirm_cmd") or "确认兑换"
    bag_cmd = (bag_cmd or sec.get("token_bag_cmd") or sec.get("status_cmd")
               or "背包 摘星")
    prompt = _query_reply(cfg, win, scale, ex_cmd,
                          accept=lambda b: any(k in b for k in
                                               ("兑换", "摘星令", "确认", "是否")),
                          timeout=20, changed=False)
    record_ledger(cfg, ledger, event="exchange", command=ex_cmd,
                  blob=(prompt or "")[:160], day=day, source=source)
    # 缺这条确认就到不了账；回执读不出也照发（没有待确认时它只会回一句无效）
    sent = _send_plain(cfg, win, scale, confirm_cmd)
    record_ledger(cfg, ledger, event="exchange_confirm", command=confirm_cmd,
                  ok=sent.get("ok"), prompt=(prompt or "")[:120], day=day,
                  source=source)
    time.sleep(1.2)
    prog, bag_blob = {}, ""
    for _ in range(2):      # 到账有延迟，查两次；第二次仍 0 就交给调用方判失败
        bag_blob = _query_reply(cfg, win, scale, bag_cmd,
                                accept=lambda b: any(k in b for k in
                                                     ("摘星", "背包", "物品",
                                                      "未找到", "没有")),
                                timeout=20, changed=False)
        prog = parse_zhaixing_progress(bag_blob or "")
        if (prog.get("token") or 0) > 0:
            break
        time.sleep(2.0)
    record_ledger(cfg, ledger, event="token_after_exchange", parsed=prog,
                  blob=(bag_blob or "")[:160], day=day, source=source)
    return {"prompt": prompt or "", "confirmed": bool(sent.get("ok")),
            "tokens": prog.get("token"), "bag": bag_blob or ""}


def _run_zhaixing_tower(cfg, win, scale, state, task=None):
    """摘星楼逐层爬塔（用户 2026-11-26 官方指令原文）。

    一轮：先查「今日摘星」判断今天能不能做（曾阵亡 → 回血补打当前层，绝不进
    下一层；主动退出/今日已结束 → 当日停手）→ 查「背包 摘星」确认有令 →
    进入#摘星楼（可选用摘星令）→ 循环「摘星#技能」：a（神威斩）每轮必发，q/w/e 走秘境+世界boss 共用冷却池，
    冷却中的跳过，放过的写进共用池；发完统一收一次回复。

    收工条件（原文）：
      · 今日摘星显示曾阵亡 → 直接续打当前层；本层补打领奖后当日停手，不进下一层
      · 阵亡 → 先发「回血」并继续发技能，打完本层领奖后才当日停手（不可进下一层、不可重开）
      · 通关 50 层 → 收工
      · 摘星令进入的当日 16 层起无钻石 → 停在第 15 层
      · 轮回石额度不足 → 当日停手；技能连续无回复 → 本轮停手（不锁当天，下轮探状态再续）

    用户 2026-11-26 补充的硬门槛：做摘星任务必须先发查指令「背包 摘星」，有摘星令
    才能做，没有令就不能做（不发进入指令、更不用轮回石顶替）。
    用户 2026-11-30：令 0 且轮回石 0（「财富」显示 0/0）→ 无法兑换，
    写 paused_day 当日暂停，不再每 15 分钟空查；次日或流水线补到令自动解除。

    爬塔进行中写 .wxmacro/zhaixing_active.json：世界boss 暂停、秘境不发技能。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    sec = cfg.raw.get("zhaixing_tower") or {}
    enter_cmd = sec.get("enter_cmd") or "进入#摘星楼"
    token_cmd = sec.get("enter_cmd_token") or "进入#摘星楼#摘星令"
    use_token = bool(sec.get("use_token"))
    prefix = sec.get("skill_prefix") or "摘星#"
    heal_cmd = sec.get("heal_cmd") or "回血"
    # 2026-12-02 用户回执「❌ 摘星令不足」：use_token 时续层也必须用令，
    # 不能退回裸「进入#摘星楼」（那条走轮回石额度，额度 0/0 必被拒，
    # 于是通关第 1 层后永远进不了第 2 层）。与「用令进绝不退回」的约定一致。
    next_cmd = sec.get("next_cmd") or (token_cmd if use_token else enter_cmd)
    status_cmd = sec.get("status_cmd") or "背包 摘星"
    max_floor = int(sec.get("max_floor", 50) or 50)
    token_stop = int(sec.get("token_stop_floor", 16) or 0)   # 0 = 不因摘星令收益封顶而停
    per_floor = int(sec.get("quota_per_floor", 10) or 10)
    ttl = int(sec.get("active_ttl_sec", 1800) or 1800)
    step_wait = int(sec.get("step_wait_sec", 20) or 20)
    max_steps = int(sec.get("max_steps", 40) or 40)
    deadline = time.time() + int(sec.get("max_round_sec", 2400) or 2400)
    ledger = sec.get("log_to") or "zhaixing"
    day = time.strftime("%Y-%m-%d")
    data = state.data.setdefault("zhaixing_tower", {})
    name_key = (task or {}).get("name") or "zhaixing_tower"
    if data.get("day") != day:
        # 跨天重置，但保留当日暂停标记（00:02 轮回流水线先跑、
        # 摘星塔 00:10 才首跑：暂停标记不能被首跑的 clear() 抹掉）
        paused = data.get("paused_day") if data.get("paused_day") == day else None
        data.clear()
        data["day"] = day
        if paused:
            data["paused_day"] = paused

    # 当日阵亡补打标记：跨进程/跨轮保留，只允许继续当前层，绝不能再进下一层。
    death_recovery = data.get("death_recovery_day") == day

    def finish(reason, status="skipped"):
        """今日收工：写 done_day 让后续 tick 静默，清进行中标记放世界boss出来。"""
        data["done_day"] = day
        data["done_reason"] = reason
        # 同时写 task_halt：due() 今天不再派发这个任务，省得每 15 分钟记一条空转日志
        halt = state.data.get("task_halt") or {}
        halt[name_key] = day
        state.data["task_halt"] = halt
        state.save()
        set_zhaixing_active(cfg, False)
        record(cfg, "zhaixing_tower_done", why=reason, floor=data.get("floor"))
        record_ledger(cfg, ledger, event="tower_done", why=reason, floor=data.get("floor"),
                      steps=data.get("steps"), day=day)
        return {"status": status, "why": reason, "floor": data.get("floor")}

    ex_max = int(sec.get("exchange_daily_max", 1) or 0)
    ex_done = int(data.get("exchange_day_count") or 0) if data.get("exchange_day") == day else 0

    def _refill_token():
        """2026-12-02 用户：摘星令不足时补令再继续——
        背包查令 → 0 就发「财富」看轮回石 → 有石发「兑换#1」+「确认兑换」
        （到账 15 个）→ 复核背包。补到返回 True，没石/兑换失败返回 False。
        """
        nonlocal ex_done
        bag = _query_reply(cfg, win, scale, status_cmd,
                           accept=lambda b: any(k in b for k in
                                                ("摘星", "背包", "物品", "未找到", "没有")),
                           timeout=20, changed=False)
        prog = parse_zhaixing_progress(bag or "")
        if (prog.get("token") or 0) > 0:
            return True
        if not sec.get("exchange_cmd") or ex_done >= ex_max:
            record_ledger(cfg, ledger, event="tower_refill_fail", reason="exchange_capped",
                          ex_done=ex_done, ex_max=ex_max, day=day)
            return False
        wealth = _query_reply(cfg, win, scale, sec.get("wealth_cmd") or "财富",
                              accept=lambda b: "轮回石" in b or "财富" in b,
                              timeout=20, changed=False)
        stones = parse_wealth(wealth or "").get("轮回石数量")
        if stones is None or stones <= 0:
            # 2026-12-06：补令失败必须留痕——之前 stones 读不出/为 0 时静默返回，
            # 分不清「没石头」还是「没读到」，排查要翻多个文件。
            record_ledger(cfg, ledger, event="tower_refill_fail", reason="no_stone",
                          stones=stones, ex_done=ex_done, ex_max=ex_max,
                          blob=(wealth or "")[:160], day=day)
            return False
        tokens = (exchange_zhaixing_token(cfg, win, scale, sec, ledger, day,
                                          bag_cmd=status_cmd, source="tower-refill")
                  or {}).get("tokens")
        if (tokens or 0) <= 0:
            record_ledger(cfg, ledger, event="tower_refill_fail", reason="exchange_empty",
                          stones=stones, tokens=tokens, ex_done=ex_done, ex_max=ex_max, day=day)
            return False
        ex_done += 1
        data["exchange_day"] = day
        data["exchange_day_count"] = ex_done
        state.save()
        return True

    def _enter_with_refill(cmd, event):
        """发进入指令；回执「摘星令不足」时先补令再重试一次，仍不足才交调用方停手。"""
        blob = _query_reply(cfg, win, scale, cmd,
                            accept=lambda b: any(k in b for k in
                                                 ("摘星", "第", "层", "轮回石", "摘星令")),
                            timeout=25)
        info = parse_zhaixing_tower(blob or "")
        if use_token and info["token_short"] and _refill_token():
            record_ledger(cfg, ledger, event="tower_token_refill", command=cmd,
                          blob=(blob or "")[:160], day=day)
            blob = _query_reply(cfg, win, scale, cmd,
                                accept=lambda b: any(k in b for k in
                                                     ("摘星", "第", "层", "轮回石", "摘星令")),
                                timeout=25)
            info = parse_zhaixing_tower(blob or "")
        record_ledger(cfg, ledger, event=event, command=cmd, parsed=info,
                      blob=(blob or "")[:300], day=day)
        return blob, info

    def _recover_death(source):
        """阵亡恢复：回血冷却时补发「药水」，确认恢复后才允许续打。"""
        healed = _query_reply(
            cfg, win, scale, heal_cmd,
            accept=lambda b: any(k in b for k in ("回血成功", "血量已满", "技能冷却")),
            timeout=20)
        record_ledger(cfg, ledger, event="tower_heal", source=source,
                      blob=(healed or "")[:200], floor=data.get("floor"), day=day)
        if any(k in (healed or "") for k in ("回血成功", "血量已满")):
            return True
        if "技能冷却" not in (healed or ""):
            return False
        potion = _query_reply(
            cfg, win, scale, "药水",
            accept=lambda b: any(k in b for k in ("药水", "疗伤药", "回血成功", "血量已满")),
            timeout=20)
        record_ledger(cfg, ledger, event="tower_potion", source=source,
                      blob=(potion or "")[:200], floor=data.get("floor"), day=day)
        return any(k in (potion or "") for k in ("回血成功", "血量已满"))

    if data.get("done_day") == day:
        return {"status": "skipped",
                "why": "今日摘星楼已收工：%s" % (data.get("done_reason") or "")}

    # 0.5) 当日暂停（用户 2026-11-30）：00:02 轮回流水线判定「无摘星令且轮回石
    #      0 无法兑换」时写 paused_day，之后每 15 分钟不再空查背包，次日自动解除。
    if data.get("paused_day") == day:
        return {"status": "skipped",
                "why": "无摘星令且轮回石 0 无法兑换，今日摘星暂停（轮回流水线判定）"}

    # 1) 第一条发「今日摘星」（用户 2026-11-30：发送今日摘星可以查看摘星任务
    #    是否可以做）。实测回执（带空格/全角冒号，normalize 已兼容）：
    #    「今日挑战层数：7/50 …当前进度：今日挑战已结束（曾阵亡/退出），
    #    不可进下一层或从第 1 层重开 轮回石额度：0/0（每层消耗10）」。
    #    曾阵亡 → 直接补打当前层；主动退出/今日已结束 → 当日收工。
    progress_cmd = sec.get("progress_cmd") or "今日摘星"
    daily_blob = _query_reply(
        cfg, win, scale, progress_cmd,
        accept=lambda b: any(k in b for k in (
            "今日摘星", "今日挑战", "可扫最高", "当前进度", "轮回石额度")),
        timeout=20, changed=False)
    daily = parse_zhaixing_progress(daily_blob or "")
    record_ledger(cfg, ledger, event="tower_daily_check", parsed=daily,
                  blob=(daily_blob or "")[:280], day=day)
    if daily.get("today_floor"):
        data["today_floor"] = daily["today_floor"]
        state.save()
    if daily.get("blocked_next"):
        # 2026-12-17 用户确认：「今日挑战已结束（曾阵亡/退出），不可进下一层或
        # 从第 1 层重开」= 今日摘星已做完，直接收工，不再回血补打。
        # 必须排在 died 分支之前：该面板同时含「曾阵亡」（died=True），
        # 旧顺序会被 died 劫走去回血补打，永远走不到收工。
        return finish("「%s」显示今日挑战已结束（曾阵亡/退出），不可进下一层" % progress_cmd)
    if daily.get("died"):
        # 纯阵亡、但面板没说「已结束」时才补打本层（2026-12-06 实测：
        # 阵亡后 Boss 仍有残血，允许「回血」后「摘星#技能」继续本层并领奖）。
        cur = daily.get("current_floor") or daily.get("today_floor") or data.get("floor")
        if cur:
            data["floor"] = cur
        data["entered_day"] = day
        data["death_recovery_day"] = day
        death_recovery = True
        state.save()
        record_ledger(cfg, ledger, event="tower_resume_after_death",
                      floor=cur, day=day, blob=(daily_blob or "")[:200])
        # 跨进程恢复时没有「本轮已回血」的内存前提：必须先回血并确认回执；
        # 回血仍在冷却则用「药水」兜底，未确认恢复前不能对着阵亡状态盲发技能。
        if not _recover_death("daily-death-recovery"):
            return {"status": "sent-unconfirmed", "floor": data.get("floor"),
                    "why": "第 %s 层阵亡补打前回血未确认，本轮停手（不锁当天，下轮继续）"
                           % (data.get("floor") or "?")}
        time.sleep(step_wait)

    # 2) 第二条查「背包 摘星」：包里有摘星令才能做（用户 2026-11-26/27）。
    #    用户强调过三次，令是门槛；没令直接兑换或跳过。阵亡补打已在层内，不查令。
    prog_blob = ""
    prog = {}
    if not death_recovery:
        prog_blob = _query_reply(cfg, win, scale, status_cmd,
                                 accept=lambda b: any(k in b for k in (
                                     "摘星", "背包", "轮回石", "层", "物品", "未找到", "没有")),
                                 timeout=20, changed=False)
        prog = parse_zhaixing_progress(prog_blob or "")
        record_ledger(cfg, ledger, event="tower_status", parsed=prog,
                      blob=(prog_blob or "")[:200], day=day)
    if use_token and prog_blob and prog.get("token") is None:
        # 回执读到了但解析不出摘星令数量（撞上没见过的措辞）：记一条原文，
        # 便于发现新回执格式并补进 parse_zhaixing_progress，避免门槛误判。
        record_ledger(cfg, ledger, event="tower_token_unknown",
                      blob=(prog_blob or "")[:200], day=day)
    quota = prog.get("quota")
    # 查令没回复 = 没确认有没有令：当场停手（用户 2026-11-27）
    if use_token and not death_recovery and prog.get("token") is None and not prog_blob:
        return {"status": "sent-unconfirmed",
                "why": "查「%s」没有回复，没确认有无摘星令，下轮再查" % status_cmd}

    if use_token and not death_recovery:
        have = prog.get("token")
        if have is not None and have <= 0:
            # 令 0（用户 2026-11-26）：先「兑换#1」再「确认兑换」换 15 个（用户
            # 2026-11-27：缺确认这步不会到账），换到就当场接着进场，不用等下一轮。
            # 每天最多 exchange_daily_max 次，防兑换失败时每 15 分钟白换一圈。
            record(cfg, "zhaixing_no_token", blob=(prog_blob or "")[:80], day=day)
            record_ledger(cfg, ledger, event="tower_no_token", parsed=prog,
                          why="背包摘星令 0", day=day)
            ex_cmd = sec.get("exchange_cmd") or ""
            do_exchange = sec.get("exchange_when_no_token", True) is not False
            ex_max = int(sec.get("exchange_daily_max", 1) or 0)
            ex_done = int(data.get("exchange_day_count") or 0) if data.get("exchange_day") == day else 0
            if do_exchange and ex_cmd and ex_done < ex_max:
                # 兑换消耗右值轮回石数量（2026-12-06 用户确认）：先「财富」确认，
                # 数量 0 就不白换，直接今日暂停；左值额度为 0 不影响兑换。
                wealth_blob = _query_reply(
                    cfg, win, scale, sec.get("wealth_cmd") or "财富",
                    accept=lambda b: "财富" in b or "轮回石" in b,
                    timeout=20, changed=False)
                stones = int(parse_wealth(wealth_blob or "").get("轮回石数量") or 0)
                record_ledger(cfg, ledger, event="tower_exchange_gate",
                              stones=stones, day=day)
                if stones <= 0:
                    data["paused_day"] = day
                    state.save()
                    record_ledger(cfg, ledger, event="tower_paused",
                                  why="摘星令 0 且轮回石 0 无法兑换，今日摘星暂停", day=day)
                    return {"status": "skipped",
                            "why": "摘星令 0 且轮回石 0 无法兑换，今日摘星暂停"}
                got = exchange_zhaixing_token(cfg, win, scale, sec, ledger, day,
                                              ex_cmd=ex_cmd, bag_cmd=status_cmd,
                                              source="tower")
                data["exchange_day"] = day
                data["exchange_day_count"] = ex_done + 1
                state.save()
                tokens = got.get("tokens")
                if tokens is not None and tokens > 0:
                    have = tokens          # 换到了：当轮继续进场爬塔
                    record_ledger(cfg, ledger, event="tower_exchange_ok",
                                  tokens=tokens, day=day)
                else:
                    return {"status": "sent-unconfirmed", "command": ex_cmd,
                            "why": "摘星令 0，已发「%s」+「%s」，背包仍读到 %s，下轮再试"
                                   % (ex_cmd, sec.get("exchange_confirm_cmd") or "确认兑换",
                                      tokens)}
            else:
                return {"status": "skipped",
                        "why": "查「%s」显示摘星令 0，今日已兑换 %d 次，有令再来"
                               % (status_cmd, ex_done)}
    elif quota is not None and quota < per_floor:
        return finish("轮回石额度 %d 不够 %d 点/层，今日不爬" % (quota, per_floor))

    # 2.5) 属性斩杀线（用户 2026-11-28 表格）：进场前发「属性」读闪避/生命/最低
    #      防御/防爆，按逐层表算出最高安全层数（①闪避÷3≥摘星命中 → 100% 闪避，
    #      妖族÷2.7；②生命÷5+最低防御×2≥摘星攻击上限 → 100% 不死，需防爆≥暴击）。
    #      今日下一层超过安全层数就当日收工，不硬闯送死（死了当天也进不了下一层）。
    attr_cmd = sec.get("attr_cmd") or "属性"
    attr_gate_on = sec.get("attr_gate", True) is not False
    safe_floor = None
    if attr_gate_on and not death_recovery:
        attr_blob = _query_reply(
            cfg, win, scale, attr_cmd,
            accept=lambda b: "属性" in b or "等级" in b, timeout=20, changed=False)
        attrs = parse_attributes(attr_blob or "")
        safe_floor = zhaixing_safe_floor(attrs)
        data["attrs_day"] = day
        data["attrs"] = attrs
        data["safe_floor"] = safe_floor
        state.save()
        record_ledger(cfg, ledger, event="tower_attr_gate", attrs=attrs,
                      safe_floor=safe_floor, blob=(attr_blob or "")[:200], day=day)
        target = int(daily.get("today_floor") or 0) + 1
        if safe_floor is not None and target > safe_floor:
            return finish("属性斩杀线：当前属性最高安全到第 %d 层，今日下一层是第 %d 层，"
                          "不进场硬闯（闪避/3、生命/5+防御×2 均不达标）" % (safe_floor, target))

    # 玩家已经在某层战斗中（今日摘星显示「当前进度:第N层(战斗中)」，多为手动/
    # 上一轮留下的进度）：标记已进场 + 用 current_floor 填当前层，跳过下面的
    # 「进入」指令直接发技能——避免重复消耗摘星令，且进场回执（「你正在挑战
    # 【Boss名】」）不带层数会导致 floor 丢失（2026-12-04 实测记成「第 ? 层阵亡」）。
    if daily.get("in_battle") and not daily.get("died") and not daily.get("blocked_next"):
        cur = daily.get("current_floor") or daily.get("today_floor")
        if cur:
            data["floor"] = cur
        if daily.get("today_floor"):
            data["today_floor"] = daily["today_floor"]
        data["entered_day"] = day
        state.save()
        record_ledger(cfg, ledger, event="tower_resume_in_battle",
                      floor=cur, day=day, blob=(daily_blob or "")[:200])

    # 3) 进场（每日仅一轮，进场后的状态记在 entered_day 上）
    if data.get("entered_day") != day:
        # 用令进（use_token）时绝不退回「进入#摘星楼」：没令就是做不了
        cmd = token_cmd if use_token else enter_cmd
        blob, info = _enter_with_refill(cmd, "tower_enter")
        if not blob:
            return {"status": "sent-unconfirmed", "command": cmd,
                    "why": "进入回复读不出，下轮再试（已确认发送才记账）"}
        if use_token and info["token_short"]:
            # 已试过补令仍不够：不花轮回石、也不判死一整天（下轮有令再来）
            data["token_short_day"] = day
            data["token_short_why"] = (blob or "").strip()[:60]
            state.save()
            record(cfg, "zhaixing_token_short", blob=(blob or "")[:60], day=day)
            record_ledger(cfg, ledger, event="tower_no_token",
                          why="进场回执摘星令不足", blob=(blob or "")[:200], day=day)
            return {"status": "skipped",
                    "why": "摘星令不足（%s），没令做不了，等有令再试"
                           % (blob or "").strip()[:40]}
        if info["no_quota"]:
            return finish("轮回石额度不足，进不去")
        if info["died"]:
            return finish("进入即阵亡（今日已挑战过），明日 0 点重置")
        if info["ended"] and not info["floor"]:
            return finish("今日已挑战/已结束（每日仅一轮），明日 0 点重置")
        data["entered_day"] = day
        if info["floor"]:
            data["floor"] = info["floor"]
        state.save()

    # 4) 逐层打：技能连发，a 必发，q/w/e 按共用冷却池
    set_zhaixing_active(cfg, True, ttl,
                        task=(task or {}).get("name") or "zhaixing_tower",
                        floor=data.get("floor"))
    misses = 0
    steps = 0

    def _skill_accept(b):
        # 2026-12-06 实测：OCR 抖动会让上一条「今日摘星」面板混进技能回执，
        # 其「曾阵亡/不可进下一层」不是新战报，必须排除，否则会反复回血。
        if any(k in b for k in ("今日摘星", "今日挑战层数", "今日可扫最高")):
            return False
        # 2026-12-14 实测（第 4/7/8 层连续 miss_pause 卡死，每天爬不上去的原因）：
        # 高层一轮技能秒不掉，战斗过程回执是「『龙霸天』使用【刑天断首刃】向
        # 『昆仑穷奇狂兽』发起一招【伏魔掌】…造成伤害144505…防守方935,495/1,080,000
        # 技能冷却 00:32:17」，通篇没有「摘星/层/气血」字样，旧 accept 把它们全部
        # 过滤掉 → blob 空 → 连续 3 轮误判「无回复」停手。补认战斗特征词；
        # 只取发送后的新块，不会把别的任务旧回执算进来。
        return any(k in b for k in (
            "摘星", "层", "阵亡", "气血", "轮回石",
            "造成伤害", "防守方", "进攻方", "发起一招", "进行反击", "技能冷却",
        ))

    for _ in range(max_steps):
        if _stopped():
            set_zhaixing_active(cfg, False)
            return {"status": "stopped", "why": "已点停止"}
        if time.time() > deadline:
            data["steps"] = steps
            state.save()
            set_zhaixing_active(cfg, True, ttl, floor=data.get("floor"))
            return {"status": "sent", "floor": data.get("floor"),
                    "why": "本轮限时到（%d 步），下一轮继续" % steps}
        now = time.time()
        ready, cooling = _shared_skills_ready(cfg, ("e", "w", "q"), now=now)
        order = [k for k in ("e", "w", "q") if k in ready] + ["a"]
        cmds = [prefix + k for k in order]
        # 2026-12-09 用户反馈：上层被（手动清场/上一轮残留伤害）打掉后，一轮连发
        # 2~4 条技能会全撞「上一层已通关」拒绝。先单发一条探针技能，命中
        # need_enter/阵亡/通关/额度不足/已结束就立刻走对应分支，不再把这一轮剩
        # 下的技能也发出去刷屏；只有探针回执显示本层仍在战斗才发完剩余技能。
        pre = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale, [cmds[0]], gap=0)
        blob = _collect_burst_replies(cfg, win, pre, want=1, accept=_skill_accept)
        info = parse_zhaixing_tower(blob)
        sent_keys = [order[0]]
        floor_live = not (info["need_enter"] or info["died"] or info["cleared"]
                          or info["no_quota"] or info["ended"])
        if floor_live and len(cmds) > 1:
            pre2 = _pre_sky_block(cfg, win)
            sends2 = _burst_send(cfg, win, scale, cmds[1:])
            blob2 = _collect_burst_replies(cfg, win, pre2, want=len(cmds) - 1,
                                           accept=_skill_accept)
            sends = sends + sends2
            blob = (blob or "") + (blob2 or "")
            info = parse_zhaixing_tower(blob)
            sent_keys = order[:]
        _mark_shared_skill_cd(cfg, sent_keys, now=now)
        _apply_shared_skill_board(cfg, blob)
        steps += 1
        data["steps"] = steps
        sent = [s["command"] for s in sends if s["ok"]]
        record_ledger(cfg, ledger, event="tower_skill", commands=sent,
                      cooling=[k for k, _ in cooling], parsed=info,
                      floor=data.get("floor"), blob=(blob or "")[:300], day=day)
        if info.get("floor") and not (death_recovery and info["cleared"]):
            # 补打胜利后的「第 N+1 层」只是禁止进入的目标层，不能覆盖当前补打层。
            data["floor"] = info["floor"]
        # 2026-11-27 实测（用户截图 @好运气）：技能被回「上一层已通关，请先
        # 发送【进入#摘星楼】挑战第5层」。这里「第5层」是**目标层**（info.floor
        # 已在上面记成 5，绝不能走 cleared 分支再 +1 成 6）。正确动作：立刻重发
        # 进入指令进这一层；若重发后仍读成 need_enter，说明进不去，停手别刷屏。
        if info["need_enter"]:
            if death_recovery:
                return finish("第 %s 层阵亡后补打完成并领奖，今日不进入下一层"
                              % (data.get("floor") or "?"))
            nxt, ninfo = _enter_with_refill(next_cmd, "tower_reenter")
            if not nxt:
                return finish("进第 %s 层无回复，停在上一层" % (data.get("floor") or "?"),
                              status="sent-unconfirmed")
            if ninfo["need_enter"]:
                # 2026-12-09：重发进入后若仍提示「上一层已通关」，说明目标层也被
                # （手动清场/上一轮残留伤害）打掉了——不是「进不去」，而是要继续
                # 往下一层推进。循环重发进入直到真正进场（回执不再是 need_enter），
                # 限 5 次防异常死循环（指令格式错/账号状态异常时停手）。
                reenter_tries = 0
                while ninfo["need_enter"] and reenter_tries < 5:
                    if ninfo.get("floor"):
                        data["floor"] = ninfo["floor"]
                    reenter_tries += 1
                    nxt, ninfo = _enter_with_refill(next_cmd, "tower_reenter")
                    if not nxt:
                        return finish("连续推进时进第 %s 层无回复，停在上一层"
                                      % (data.get("floor") or "?"),
                                      status="sent-unconfirmed")
                if ninfo["need_enter"]:
                    return finish("连续重发进入 5 次仍需先进入第 %s 层，停手待人工确认"
                                  % (ninfo.get("floor") or data.get("floor") or "?"),
                                  status="sent-unconfirmed")
            if ninfo["died"] or ninfo["ended"] or ninfo["no_quota"]:
                why = ("阵亡" if ninfo["died"] else
                       "摘星令不足" if ninfo["token_short"] else
                       "轮回石额度不足" if ninfo["no_quota"] else "今日已结束")
                # 2026-12-06：摘星令不足可恢复（之后有轮回石就能「兑换#1」换 15 个令
                # 续爬），不能写 done_day/task_halt 锁死当天——只收本轮，下一轮 tick
                # 第 2 步背包令=0 时会自动兑换补令再续爬。阵亡/已结束/轮回石额度不足
                # 才是当日终局，仍 finish。与「首次进场没令不锁当天」的既有行为对齐。
                if ninfo["token_short"] and not (ninfo["died"] or ninfo["ended"]):
                    set_zhaixing_active(cfg, False)
                    record_ledger(cfg, ledger, event="tower_token_pause",
                                  floor=data.get("floor"), day=day,
                                  why="摘星令不足，可恢复暂停（有轮回石时下轮补令续爬）")
                    return {"status": "skipped", "floor": data.get("floor"),
                            "why": "进第 %s 层摘星令不足，本轮暂停（有轮回石可兑换时下轮自动补令续爬）"
                                   % (data.get("floor") or "?")}
                return finish("进第 %s 层被拒（%s），停在上一层" % (data.get("floor") or "?", why))
            if ninfo["floor"] and ninfo["floor"] >= int(data.get("floor") or 0):
                data["floor"] = ninfo["floor"]
            state.save()
            set_zhaixing_active(cfg, True, ttl, floor=data.get("floor"))
            continue
        if info["died"]:
            # 2026-12-06 实测原文：「请先【回血】，再发送【摘星#技能】继续本层挑战」。
            # 回血不是收工：保留当前层和补打标记，下一批技能继续打残留的 Boss。
            death_recovery = True
            data["death_recovery_day"] = day
            data["entered_day"] = day
            state.save()
            # 只收真实回血/冷却回执；accept=True 会误收并发任务的魔王播报。
            # 回血冷却时发「药水」恢复；两者都未确认则本轮停手，下轮继续补打。
            if not _recover_death("skill-death-recovery"):
                return {"status": "sent-unconfirmed", "floor": data.get("floor"),
                        "why": "第 %s 层阵亡补打前回血未确认，本轮停手（不锁当天，下轮继续）"
                               % (data.get("floor") or "?")}
            time.sleep(step_wait)
            continue
        if info["no_quota"]:
            return finish("%s，停在第 %s 层"
                          % ("摘星令不足" if info["token_short"] else "轮回石额度不足",
                             data.get("floor") or "?"))
        if info["cleared"]:
            if death_recovery:
                return finish("第 %s 层阵亡后补打完成并领奖，今日不进入下一层"
                              % (data.get("floor") or "?"))
            data["floor"] = int(data.get("floor") or 0) + 1
            state.save()
            if data["floor"] >= max_floor:
                return finish("已通关 %d 层" % max_floor)
            if use_token and token_stop and data["floor"] >= token_stop:
                return finish("摘星令进入的当日 %d 层起无钻石，停在第 %d 层"
                              % (token_stop, data["floor"] - 1))
            # 属性斩杀线：下一层超过安全层数就收工，不进场送死（2026-11-28）
            if attr_gate_on and safe_floor is not None and data["floor"] > safe_floor:
                return finish("属性斩杀线：当前属性最高安全到第 %d 层，第 %d 层不进"
                              "（避免阵亡封今日进度）" % (safe_floor, data["floor"]))
            # 进下一层：原文没给单独的「下一层」指令，按「再次进入」续层；
            # 令不够时先补令（_enter_with_refill）再进，不直接收工。
            nxt, ninfo = _enter_with_refill(next_cmd, "tower_next")
            if not nxt:
                return finish("进第 %d 层无回复，停在上一层" % data["floor"],
                              status="sent-unconfirmed")
            if ninfo["died"] or ninfo["ended"] or ninfo["no_quota"]:
                why = ("阵亡" if ninfo["died"] else
                       "摘星令不足" if ninfo["token_short"] else
                       "轮回石额度不足" if ninfo["no_quota"] else "今日已结束")
                # 2026-12-06：同 need_enter 分支——摘星令不足可恢复，不锁当天，
                # 只收本轮，下一轮自动兑换补令续爬；终局（阵亡/结束/轮回石不足）才 finish。
                if ninfo["token_short"] and not (ninfo["died"] or ninfo["ended"]):
                    set_zhaixing_active(cfg, False)
                    record_ledger(cfg, ledger, event="tower_token_pause",
                                  floor=data["floor"], day=day,
                                  why="摘星令不足，可恢复暂停（有轮回石时下轮补令续爬）")
                    return {"status": "skipped", "floor": data["floor"],
                            "why": "进第 %d 层摘星令不足，本轮暂停（有轮回石可兑换时下轮自动补令续爬）"
                                   % data["floor"]}
                return finish("进第 %d 层被拒（%s），停在上一层"
                              % (data["floor"], why))
            if ninfo["floor"] and ninfo["floor"] >= data["floor"]:
                # 层数只增不减：回复里若是「第 1 层」面板/回显，不能把进度倒回去
                data["floor"] = ninfo["floor"]
            state.save()
            set_zhaixing_active(cfg, True, ttl, floor=data.get("floor"))
            continue
        if not blob:
            misses += 1
            if misses >= 3:
                # 2026-12-06：连续无回复可能是 OCR 抖动/群刷屏/已阵亡。轮内必须停手
                # 防盲发，但不应直接锁死当天——改为可恢复收本轮（清 zhaixing_active），
                # 下一轮 tick 先查「今日摘星」：已阵亡→回血补打当前层；仍存活/在战斗→续打。
                set_zhaixing_active(cfg, False)
                record_ledger(cfg, ledger, event="tower_miss_pause",
                              floor=data.get("floor"), day=day, misses=misses,
                              why="连续 3 轮摘星技能无回复，本轮停手（可恢复，下轮探状态再续）")
                return {"status": "sent-unconfirmed", "floor": data.get("floor"),
                        "why": "连续 3 轮摘星技能无回复，本轮停手（不锁当天，下一轮探状态再续）"}
        else:
            misses = 0
        time.sleep(step_wait)

    state.save()
    set_zhaixing_active(cfg, True, ttl, floor=data.get("floor"))
    return {"status": "sent", "floor": data.get("floor"),
            "why": "本轮 %d 步未收工，下一轮继续" % max_steps}


def _lunhui_boss_active(block):
    """屏幕回复块是否显示「轮回boss 战斗进行中」（别人召唤的）。

    机器人播报实测（测试里的 BOSS_LUNHUI_BLOB）：
      「轮回boss【××】战斗进行中，发送boss#a继续攻击」
    只有同时出现「轮回boss」和进行中/继续攻击才算，避免把「你对boss累计伤害」
    这类普通世界boss播报误判成轮回boss（那是自己/别人在打世界boss，不用等）。
    """
    s = ocr.normalize(block or "").replace(" ", "")
    if "轮回boss" not in s:
        return False
    return any(k in s for k in ("战斗进行中", "继续攻击", "进行中", "战斗中"))


def _run_lunhui_boss(cfg, win, scale, state, task=None):
    """凌晨轮回boss + 兑换摘星令流水线（用户 2026-11-26）。

    顺序（用户原话）：
      1) 发「财富」读轮回石「额度/数量」：左值额度供轮回boss，右值数量供兑换
      2) 屏幕 poll：别人发了轮回boss（战斗进行中）就等他打完，
         期间自己不召唤、不抢；超时放弃本轮召唤
      3) 没人打且额度 N>0 → 发「轮回boss#N」（有多少额度发多少），
         紧接着立刻发「boss#a」抢归属，不让别人抢（用户选只发 a）
      4) 发「背包 摘星」查令（用户 2026-11-30 改：原「背包 摘星令」读不出）。
         兑换消耗右值轮回石数量：数量 0 → 不白换；包里有令 → 摘星照常，
         包里也没令 → 写 zhaixing_tower.paused_day，摘星任务当日暂停

    「轮回boss#N」「兑换#1」命中 forbidden，但它们是用户明确授权的自动化，
    由本 routine 内部构造发送（forbidden 只在 _execute_task 顶层按 command 查一次）。
    每天一次：at 任务本身每天一次，done_day 兜底控制台「立即执行」的重复点击。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    sec = cfg.raw.get("lunhui_boss") or {}
    wealth_cmd = sec.get("wealth_cmd") or "财富"
    bag_cmd = sec.get("token_bag_cmd") or "背包 摘星令"
    exchange_cmd = sec.get("exchange_cmd") or "兑换#1"
    summon_tpl = sec.get("summon_cmd") or "轮回boss#%d"
    grab_cmd = sec.get("grab_skill") or "boss#a"
    wait_other = int(sec.get("wait_other_sec", 600) or 600)
    poll_sec = max(2, int(sec.get("poll_sec", 15) or 15))
    ledger = sec.get("log_to") or "lunhui"
    day = time.strftime("%Y-%m-%d")

    data = state.data.setdefault("lunhui_boss", {})
    if data.get("done_day") == day:
        return {"status": "skipped", "why": "今日轮回boss流水线已跑过"}
    name_key = (task or {}).get("name") or "lunhui_boss"

    def finish(status, why, **extra):
        data["done_day"] = day
        data["done_reason"] = why
        # task_halt：今天不再派发这条 at 任务（控制台重复执行也静默）
        halt = state.data.get("task_halt") or {}
        halt[name_key] = day
        state.data["task_halt"] = halt
        state.save()
        record_ledger(cfg, ledger, event="lunhui_done", status=status,
                      why=why, day=day, **extra)
        return {"status": status, "why": why, **extra}

    # 1) 财富读轮回石额度/数量。changed=True 扫描新增块，避免被刷屏挤掉。
    wealth_blob = _query_reply(
        cfg, win, scale, wealth_cmd,
        accept=lambda b: "财富" in b or "轮回石" in b,
        timeout=20)
    w = parse_wealth(wealth_blob or "")
    stones = int(w.get("轮回石额度") or 0)       # 左值：轮回boss可用额度
    stone_qty = int(w.get("轮回石数量") or 0)   # 右值：兑换摘星令可用数量
    record_ledger(cfg, ledger, event="wealth", parsed=w, day=day)
    if not wealth_blob:
        # 2026-12-01：财富读不出时不能按「0 轮回石」收尾——finish 会写 done_day，
        # 一次 OCR 失败就把当天整条流水线作废。返回 failed，宽限期内重试。
        return {"status": "failed", "why": "财富读不出，本轮不召唤（宽限期内重试）"}
    if _stopped():
        return {"status": "stopped", "why": "已点停止"}

    # 2) 屏幕 poll：别人在打轮回boss 就等他打完，自己不插手
    deadline = time.time() + wait_other
    waited = 0
    timed_out = False
    while time.time() < deadline:
        if _stopped():
            return {"status": "stopped", "why": "已点停止"}
        try:
            blocks = _sky_blocks(_capture_lines(cfg, win))
        except Exception:
            blocks = []
        if not any(_lunhui_boss_active(b) for b in blocks):
            break
        time.sleep(poll_sec)
        waited += poll_sec
    else:
        timed_out = True
    if timed_out:
        return finish("skipped",
                      "别人轮回boss战斗超过 %ds 仍未结束，本轮放弃召唤" % wait_other,
                      waited=waited, stones=stones)
    if waited:
        record_ledger(cfg, ledger, event="waited_other", waited=waited, day=day)

    # 3) 召唤 + 立刻发 a 抢归属。两条在 SEND_LOCK 内连发，间隔压到最小。
    sent = {"stones": stones, "stone_qty": stone_qty}
    if stones > 0:
        summon = summon_tpl % stones if "%d" in summon_tpl else summon_tpl
        sends = _burst_send(cfg, win, scale, [summon, grab_cmd], gap=0.3)
        record_ledger(cfg, ledger, event="summon",
                      commands=[s["command"] for s in sends], stones=stones, day=day)
        sent.update({"summon": summon, "grab": grab_cmd})
    else:
        record_ledger(cfg, ledger, event="no_stones", why="轮回石额度 0，不召唤", day=day)

    # 4) 背包查摘星令（用户 2026-11-30：发「背包 摘星」，回执「［24］摘星令（14）」）。
    #    兑换摘星令只消耗右值数量；左值额度为 0 不影响兑换（如 0/1 仍可兑换）。
    #    包里有令 → 摘星照常做；包里也没令且数量为 0 → 今日暂停摘星。
    can_exchange = stone_qty > 0
    bag_blob = _query_reply(
        cfg, win, scale, bag_cmd,
        accept=lambda b: "摘星令" in b or "背包" in b,
        timeout=20, changed=False)
    prog = parse_zhaixing_progress(bag_blob or "")
    tokens = prog.get("token")
    exchanged = False
    if can_exchange and tokens is not None and tokens <= 0:
        # 两段式：兑换#1 → 确认兑换（用户 2026-11-27：只发兑换不到账）
        got = exchange_zhaixing_token(cfg, win, scale, sec, ledger, day,
                                      ex_cmd=exchange_cmd, bag_cmd=bag_cmd,
                                      source="lunhui")
        exchanged = True
        if got.get("tokens") is not None:
            tokens = got["tokens"]
    zdata = state.data.setdefault("zhaixing_tower", {})
    if tokens is not None and tokens > 0:
        zdata.pop("paused_day", None)          # 有令了：解除可能的今日暂停
        state.save()
    elif tokens == 0 and not can_exchange:
        zdata["paused_day"] = day              # 无令且无石：摘星任务今日暂停
        state.save()
        record_ledger(cfg, ledger, event="zhaixing_paused",
                      why="轮回石数量 %d 无法兑换且背包无摘星令，今日摘星暂停" % stone_qty,
                      day=day)
    record_ledger(cfg, ledger, event="token_check", tokens=tokens, day=day)
    sent.update({"tokens": tokens, "exchanged": exchanged})
    return finish("sent", "轮回石额度%d/数量%d→%s，摘星令%s%s%s"
                  % (stones, stone_qty, sent.get("summon") or "跳过召唤", tokens,
                     "，已兑换并确认补令" if exchanged else "",
                     "，今日摘星暂停" if (tokens == 0 and not can_exchange) else ""),
                  **sent)


# 打怪召唤出的怪（截图实测「阴影中窜出一只凶兽…【怪物档案】【龙骨守卫】…
# 【boss#a】普攻 【boss#q/w/e】技能 【逃跑】」）和世界boss 是同一组 boss#a/q/w/e
# 技能、共用一份冷却池。用户 2026-11-27：发完「打怪」必须接着发技能把怪打掉，
# 不能像以前只发一条召唤就结束（08:01 召唤出龙骨守卫后 3 分钟没发技能，怪一直挂着）。
def _is_daguai_exhausted(blob):
    """游戏回执「今日打怪次数已达上限」→ 打怪当天已满额。"""
    compact = ocr.normalize(blob or "").replace(" ", "")
    return "打怪" in compact and any(k in compact
                                     for k in ("已达上限", "次数已用", "次数用尽", "已用完"))


def _is_daguai_summon_reply(blob):
    """打怪召唤成功的回复：出现怪物档案/普攻提示/boss#a。"""
    if not blob:
        return False
    compact = ocr.normalize(blob).replace(" ", "")
    return any(k in compact for k in ("怪物档案", "普攻", "boss#a", "凶兽", "拦住了你的去路"))


def _is_daguai_summon_result(blob):
    """打怪召唤只收怪物档案/副本拒回/已达上限，排除采集与世界 BOSS 消息。"""
    compact = ocr.normalize(blob or "")
    if parse_boss_not_in_group(compact) or any(k in compact for k in WORLDBOSS_REPLY_HINTS):
        return False
    return (any(k in compact for k in ("怪物档案", "凶兽", "拦住了你的去路", "已有怪"))
            or ("请先发送" in compact and "副本" in compact)
            or _is_daguai_exhausted(blob))


def _is_daguai_attack_reply(blob):
    """打怪技能只收自己的怪物战果；世界 BOSS 战报/拒回不混入台账。"""
    compact = ocr.normalize(blob or "")
    if parse_boss_not_in_group(compact) or any(k in compact for k in WORLDBOSS_REPLY_HINTS):
        return False
    return "今日打怪" in compact or (
        "被击败" in compact and ("经验" in compact or "金币" in compact))


def _daguai_pre_enter(cfg, win, scale, state, dual_end_cmd, enter_tpl, now):
    """打怪前置：结束双修 → 按等级进副本层（含被拦自愈、层数被拒抬层重试）。

    2026-12-07 提速：等级缓存 6 小时内直接用，不再每轮花 30~60 秒查「角色」。
    """
    pre0 = _pre_sky_block(cfg, win)
    sent0 = _send_plain(cfg, win, scale, dual_end_cmd, wait=2.0)
    blob0 = _collect_burst_replies(cfg, win, pre0, want=1, settle=1.0, timeout=6.0)
    record(cfg, "daguai_pre", step="dual_end", command=dual_end_cmd,
           ok=bool(sent0.get("ok")), raw=(blob0 or "")[:120])
    layer = None
    if "{layer}" in enter_tpl:
        prev = state.data.get("daguai_layer") or {}
        if prev.get("layer") and now - float(prev.get("at") or 0) < 6 * 3600:
            layer = int(prev["layer"])
            note = "等级缓存 %d 级 → 第 %d 层（6h 内免查）" % (
                int(prev.get("level") or 0), layer)
        else:
            level, layer = _dd_dungeon_layer(cfg, win, scale)
            if level > 1:
                state.data["daguai_layer"] = {"layer": layer, "level": level, "at": now}
                state.save()
                note = "角色等级 %d → 第 %d 层" % (level, layer)
            else:
                layer = int(prev.get("layer") or 1)
                note = "角色等级读不出，沿用上次第 %d 层" % layer
        enter_cmd = enter_tpl.replace("{layer}", str(layer))
    else:
        enter_cmd = enter_tpl
        note = ""
    pre1 = _pre_sky_block(cfg, win)
    sent1 = _send_plain(cfg, win, scale, enter_cmd, wait=2.0)
    blob1 = _collect_burst_replies(cfg, win, pre1, want=1, settle=1.0, timeout=6.0)
    # 进副本被拦的自愈（2026-11-29 21:24 实测）：「结束双修」的回复可能错位/未生效，
    # 游戏在「进入副本」时才回「双修中无法进入副本，请先【结束双修】」——若不补救，
    # 整轮打怪废掉（当天只打出 2/8）。按拦截原因补一轮，只补一次防死循环：
    #   提到双修 → 补「结束双修」再重进；提到旧副本挂着 → 补「结束副本」再重进。
    retried = ""
    if blob1 and ("双修" in blob1 or "正在副本中" in blob1):
        fix_cmd = dual_end_cmd if "双修" in blob1 else "结束副本"
        pre1b = _pre_sky_block(cfg, win)
        sent_fix = _send_plain(cfg, win, scale, fix_cmd, wait=2.0)
        _collect_burst_replies(cfg, win, pre1b, want=1, settle=1.0, timeout=6.0)
        pre1c = _pre_sky_block(cfg, win)
        sent1 = _send_plain(cfg, win, scale, enter_cmd, wait=2.0)
        blob_retry = _collect_burst_replies(cfg, win, pre1c, want=1, settle=1.0,
                                            timeout=6.0)
        retried = "%s → %s 回复: %s" % (fix_cmd, enter_cmd, (blob_retry or "")[:80])
        blob1 = (blob1 or "") + " || retry: " + (blob_retry or "")
        record(cfg, "daguai_pre", step="enter_retry", command=fix_cmd,
               ok=bool(sent1.get("ok")), raw=(blob_retry or "")[:120])
    # 层数被拒的自愈（用户 2026-11-30 截图实测）：「❌该副本对你来说太简单了，
    # 请挑战更高层数」= 等级读不出时发了过低的层（100+ 级发 #1 必被拦）。
    # 往上抬 5 层重试，最多 3 次（1→6→11→16），100+ 级两次内必中；回执不再是
    # 「太简单」就停。状态机进层走 daguai_layer 等级缓存，正常不会再发第 1 层。
    esc = 0
    while ("{layer}" in enter_tpl and blob1
           and ("太简单" in blob1 or "更高层数" in blob1) and esc < 3):
        esc += 1
        # 2026-12-19 新回执带「目前等级都102了，应该进入副本#10」→ 优先按提示层进，
        # 避免盲抬 5 层跳过正确层；读不出提示仍按 +5 抬层。
        hinted_level, hinted_layer = _dd_level_from_blob(blob1)
        if hinted_layer > (layer or 0):
            layer = hinted_layer
        else:
            layer = min(20, (layer or 1) + 5)
        if hinted_level > 1:
            state.data["daguai_layer"] = {"layer": layer, "level": hinted_level,
                                          "at": time.time()}
            state.save()
        enter_cmd = enter_tpl.replace("{layer}", str(layer))
        pre1d = _pre_sky_block(cfg, win)
        sent1 = _send_plain(cfg, win, scale, enter_cmd, wait=2.0)
        blob_esc = _collect_burst_replies(cfg, win, pre1d, want=1, settle=1.0,
                                          timeout=6.0)
        retried = (retried + " || " if retried else "") + "%s 回复: %s" % (
            enter_cmd, (blob_esc or "")[:60])
        blob1 = blob_esc or ""
        record(cfg, "daguai_pre", step="enter_escalate", command=enter_cmd,
               layer=layer, ok=bool(sent1.get("ok")), raw=(blob1 or "")[:120])
    record(cfg, "daguai_pre", step="enter", command=enter_cmd, layer=layer,
           ok=bool(sent1.get("ok")) or "已切换到【" in (blob1 or ""),
           note=note, retried=retried, raw=(blob1 or "")[:120])


def _run_daguai(cfg, win, scale, state, task=None):
    """打怪冒险：发「打怪」召唤怪 → 按共用冷却池连发 boss#a/q/w/e 打怪。

    与世界boss/秘境共用技能冷却池（_shared_skill_pool）；争霸/乱斗不受影响。
    怪没打死不要紧，下一次 daguai（半小时后）再召唤再打，daily_max 控制总次数。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    now = time.time()
    day = time.strftime("%Y-%m-%d")
    name = (task or {}).get("name") or "daguai"

    # 游戏回执已报今日打怪满额（本地漏记也认）：直接跳过，不再空发打怪。
    gprog = _daguai_game_progress(state, now)
    if gprog and gprog[0] >= gprog[1]:
        return {"status": "skipped", "command": "打怪", "summoned": False, "skills": [],
                "why": "游戏回执今日打怪 %d/%d 已满，不再召唤" % gprog}

    # 0a) 双修没满 12h 绝不能被「打怪」的预处理「结束双修」打断
    #     （实测 10:07 把只挂了 26 分钟的双修结束掉，白丢挂机经验）。
    #     2026-12-03 用户：满 12h 后打怪不限时段，不再受 dungeon_loop 的
    #     凌晨窗口约束；只有未满 12h 才整轮跳过，避免白天永远打不完配额。
    #     本来就不在双修（副本中/未挂机）时照旧执行，不影响打怪配额。
    #     只认状态机显式记下的 dual_dungeon（不用 _dd_state 反推，避免刚启动时
    #     把「副本中/未知」误当双修而永久跳过打怪）；仍以游戏「状态」回复为准。
    dd = state.data.get("dual_dungeon") or {}
    obs0 = None
    if dd.get("phase") == "dual" and isinstance(dd.get("started_at"), (int, float)):
        obs, _err = _dd_observe(cfg, win, scale)
        obs0 = obs
        started = float(dd.get("started_at"))
        elapsed = now - started
        mode = "dual"
        if obs is not None:
            mode = obs["mode"]
            if obs["minutes"] is not None:
                elapsed = obs["minutes"] * 60
                started = now - elapsed
        if (mode == "dual" and elapsed < DUAL_CYCLE_SEC
                and not _dd_crossed_day(started, now)):
            return {"status": "skipped",
                    "why": "双修当天未满 12 小时（%.1f/12h），打怪不结束双修" % (elapsed / 3600.0)}

    # 0) 用户 2026-11-29：打怪优先于双修——先「结束双修」，再「进入副本#N」，
    #    否则角色在双修里，「打怪」只会被「请先发送【开始副本】或【进入副本#层数】」
    #    拦回，8 次配额全白烧。不在双修时「结束双修」回复无副作用；已在副本时
    #    进层指令被拦也不影响后续召唤（有怪直接读档案接技能）。
    #    层数按角色等级每 10 级 +1（107 级→#10，110 级→#11，2026-11-29 用户）：
    #    enter_cmd 含 {layer} 占位符时，结束双修后发「角色」查等级动态算层；
    #    等级读不出沿用上次成功层数兜底，再没有才回第 1 层；写死的按原文发。
    dual_end_cmd = (task or {}).get("dual_end_cmd") or "结束双修"
    enter_tpl = (task or {}).get("enter_cmd") or "进入副本#{layer}"
    # 2026-12-07 提速：状态已是「副本探索中」时跳过「结束双修/进入副本」前置
    # （两条指令各带发送确认 + 回执窗，约 30~40 秒）。读不出状态/不在副本时
    # 保持原流程，避免真不在副本时打怪被「请先进入副本」拦回。
    obs = obs0 if obs0 is not None else _dd_observe(cfg, win, scale)[0]
    if obs and obs.get("mode") == "dungeon":
        record(cfg, "daguai_pre", step="enter", command="", ok=True,
               note="状态=副本探索中，跳过结束双修/进入副本前置")
    else:
        _daguai_pre_enter(cfg, win, scale, state, dual_end_cmd, enter_tpl, now)

    # 1) 发「打怪」，确认指令发出去就立刻接技能（用户 2026-12-06：打怪后必须
    #    立即发送技能，不能等召唤回执慢慢 OCR，更不能因为回执读不到就整轮不打）。
    #    召唤回执只留一个很短的确认窗，用来当场发现「不在副本」的拒绝；回执读不到
    #    或「你已有怪物」都照常连发技能，否则怪会一直挂着。
    with act.SEND_LOCK:
        pre = _pre_sky_block(cfg, win)
        summon = _send_plain(cfg, win, scale, "打怪", wait=1.2)
        blob = _collect_burst_replies(cfg, win, pre, want=1, settle=0.2, timeout=1.8,
                                      accept=_is_daguai_summon_result)
        summoned = _is_daguai_summon_reply(blob)
        record(cfg, "daguai_summon", ok=bool(summon.get("ok")), summoned=summoned,
               raw=(blob or "")[:200])
        # 游戏回执「今日打怪次数已达上限」→ 打怪当天已满额。旧逻辑只认
        # 「今日打怪 X/8」，读不到就继续空召唤，副本永远收不了尾
        # （用户 2026-12-10 打怪 4 小时做不完，实际游戏侧已达上限 8 次）。
        if _is_daguai_exhausted(blob):
            cap = int((task or {}).get("daily_max") or 8)
            state.data["daguai_game"] = {"date": day, "count": cap, "cap": cap}
            # 2026-12-13 用户：游戏已报满额，本地台账也得跟着记满，否则控制台
            # 「今日次数」/任务今日次数还停在 6/8，看着像没记台账。
            dt = state.data.setdefault("daily_tasks", {}).setdefault("daguai", {})
            dt[day] = max(int(dt.get(day) or 0), cap)
            state.save()
            record(cfg, "daguai_exhausted", cap=cap, raw=(blob or "")[:200])
            return {"status": "skipped", "command": "打怪", "summoned": False,
                    "skills": [],
                    "why": "游戏回执今日打怪已达上限，校准 %d/%d 满，当天停止" % (cap, cap)}
        # 角色根本不在打怪副本：这条打怪必然无效，返回 skipped 不计入 daily_max
        # （用户 2026-11-29：早上 8 次全被拦回却把配额烧满，游戏侧额度没用）。
        if "请先发送" in (blob or "") and "副本" in (blob or ""):
            return {"status": "skipped", "command": "打怪", "summoned": False,
                    "skills": [],
                    "why": "不在打怪副本（%s），本轮不计次数，下轮重试" % (blob or "")[:30]}
        # 指令没确认发出且没有任何召唤回执（2026-12-07 日志修复）：两台 VM 上
        # OCR 长期确认不到，但游戏实际已收到打怪（状态面板有打怪冷却）。旧逻辑
        # 整轮放弃 → 怪不死、次数永远 0/8、副本永远收不了尾。现在照常连发技能
        # 把可能已召出的怪打掉；本轮仍按未确认处理，不计入 8 次配额。
        unconfirmed = not summon.get("ok") and not summoned and not blob
        _note_daguai_game_progress(state, blob, now_ts=now)

        # 2) 立刻按共用冷却池挑可用技能（e/w/q 到点的 + a 无 CD 必发）。冷却用
        #    当前时间重算：前面的结束双修/进副本可能已经花了两三分钟，沿用函数
        #    入口的 now 会把已经到点的技能误判成冷却中，导致一条技能都不发。
        now = time.time()
        ready_keys, cooling = _worldboss_skills_ready(state, cfg, ("e", "w", "q"), now=now)
        order = [k for k in ("e", "w", "q") if k in ready_keys] + ["a"]
        cmds = ["boss#" + k for k in order]
        pre2 = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale, cmds)
    sent_cmds = [s["command"] for s in sends if s["ok"]]
    if not sent_cmds:
        rec = {"task": name, "commands": [], "attempted": cmds,
               "cooling": [k for k, _ in cooling], "raw": ""}
        record(cfg, "daguai_attack", **rec)
        return {"status": "skipped", "command": "打怪", "summoned": True,
                "skills": [], "cooling": [k for k, _ in cooling],
                "why": "技能指令均未确认发送，本轮不计打怪次数，下轮重试"}
    hit_blob = _collect_burst_replies(cfg, win, pre2, want=len(sent_cmds),
                                      accept=_is_daguai_attack_reply)
    _note_daguai_game_progress(state, hit_blob, now_ts=now)
    sent_order = [c.rsplit("#", 1)[-1] for c in sent_cmds]
    _mark_worldboss_skill_cd(state, cfg, sent_order, now=now)
    cd_board = _apply_worldboss_skill_board(state, cfg, hit_blob, now=now)
    state.save()
    rec = {"task": name, "commands": sent_cmds, "attempted": cmds,
           "cooling": [k for k, _ in cooling], "raw": (hit_blob or "")[:200]}
    if cd_board:
        rec["cd_left"] = {k: (round(v[1] - now, 1) if v[1] else "ready")
                          for k, (_, v) in cd_board.items()}
    record(cfg, "daguai_attack", **rec)
    out = {"status": "sent", "command": "打怪+" + ",".join(sent_cmds),
           "summoned": True, "skills": sent_cmds, "cooling": [k for k, _ in cooling]}
    if unconfirmed:
        # 打怪指令未确认：技能已补发，但本轮不消耗每日 8 次配额（2026-12-07）。
        out.update(status="skipped", summoned=False, unconfirmed=True,
                   why="打怪指令未确认发出，已补发技能但不计次数")
    return out


def _run_worldboss(cfg, win, scale, state):
    token = _worldboss_round_ctx.set(True)
    try:
        return _run_worldboss_inner(cfg, win, scale, state)
    finally:
        _worldboss_round_ctx.reset(token)


def _current_group_name():
    return str(_GROUP_STATE.get("name") or "")


def _mark_boss_group(data):
    """探测存活/打出伤害时记下 boss 所在群，之后被拒/探测都回到这个群。"""
    g = _current_group_name()
    if g:
        data["boss_group"] = g


def _switch_to_boss_group(cfg, win, target):
    """切回 boss 群并重置沉默计时：否则旧计时会在下一次查询立刻把群切走。"""
    act.switch_chat(cfg, win, target)
    _GROUP_STATE.update(name=target, silent_since=time.time())


def _worldboss_rotation_targets(cfg, current):
    """从当前群之后开始循环排列目标群；只使用当前生效的勾选列表。"""
    names, seen = [], set()
    for name in safety.target_needles(cfg):
        name = str(name).strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if current in names:
        idx = names.index(current)
        names = names[idx + 1:] + names[:idx]
    return [name for name in names if name != current]


def _rotate_worldboss_group(cfg, win, scale, state, data, now, reason):
    """逐群寻找存活 Boss；本轮换群期间不主动发「世界boss」。

    2026-12-19 用户：攻击被拒「需在召唤它的群内战斗」时，要么切其他群打，
    要么发「世界boss」。各群都转完仍没有可打 Boss 时：已知真实召唤冷却
    （summon_at）就等到点重试；否则不能当成本群击杀干等 30 分钟，要放下
    need_summon 让下一轮（哪怕赶路轮）立刻发「世界boss」召唤/查询。
    """
    queue = list(data.get("rotation_queue") or [])
    while queue:
        target = queue.pop(0)
        # 轮换只改变当前攻击群；保留来源群的真实召唤冷却，全部无可打 Boss
        # 时仍能按游戏回执到点重试。找到存活 Boss 后再清旧冷却。
        data.update(alive=True, group_retry=0,
                    rotation_active=True, rotation_queue=queue)
        state.save()
        try:
            _switch_to_boss_group(cfg, win, target)
        except Exception as exc:
            record(cfg, "worldboss_rotation_switch", to=target, ok=False,
                   reason=reason, why=str(exc)[:120])
            continue
        data["boss_group"] = target
        state.save()
        record(cfg, "worldboss_rotation_switch", to=target, ok=True, reason=reason)
        return _run_worldboss(cfg, win, scale, state)
    data.update(alive=False, group_retry=0,
                rotation_active=False, rotation_queue=[])
    summon_on_empty = bool(data.pop("rotation_summon_on_empty", False))
    if not data.get("summon_at"):
        if summon_on_empty:
            data.update(alive=None, dead_at=None, need_summon=1)
            state.save()
            record(cfg, "worldboss_rotation_done", why="各群均无存活 Boss，下一轮发世界boss召唤")
            return {"status": "sent", "why": "各群均无存活 Boss，下轮重新探测并召唤世界boss"}
        data["dead_at"] = now
    state.save()
    record(cfg, "worldboss_rotation_done", why="各群均无存活 Boss，进入召唤冷却等待")
    return {"status": "sent", "why": "各群均无存活 Boss，本轮停止并进入召唤冷却等待"}


def _run_worldboss_inner(cfg, win, scale, state):
    """世界boss 24 小时循环（用户 2026-11-20 规则）。

    - 打死后半小时才能再召唤：boss 已死/读不到就发「世界boss」查询/召唤，
      死亡后等 summon_min_sec 再试，查询间隔至少 attempt_min_sec。
      2026-12-17 起，本群确认击杀后先原地发一次「世界boss」：已有/新召唤 Boss
      就原地续打；明确召唤冷却才按生效目标群列表逐群切换攻击，找到存活 Boss 后留群输出。
    - 活着就每轮把四个技能各发一次（用户 2026-11-21）：用户 2026-11-22 改为
      技能连发——不再发「技能」看面板（只有争霸查面板），按秘境+世界boss 共用
      冷却池（2026-11-25 用户：同一组技能冷却共用）把 e>w>q 里到点的连发，a 无
      CD 每轮必放；连发后统一读一次回复（判击杀/血量）。回复里的技能
      面板 cd:HH:MM:SS 是墙钟到点时刻，据此修正共用池，读不到面板才回退 120 秒。
      争霸用自己的面板独立判冷却、乱斗仍用 skill_cd，都不进这个池。
    - 血量低于 heal_below_ratio 先发「回血」再打（用户 2026-11-20：「状态」查血量），
      回血后记 heal_cd 冷却，冷却内不再重复查。
    - 用户 2026-12-05：「状态」里的 今日已进攻X/24场 是每日进攻上限；满额后
      当日停发所有 boss 技能，状态识别失败也沿用已保存的满额标记，次日重置。
      轮回boss 是独立任务，群里的轮回boss 文字不影响世界boss，读到也照常查询重探。
    """
    if state is None:
        return {"status": "failed", "why": "缺状态"}
    # 摘星首轮查询、在途战斗和收尾期间都让路；结束后下一轮自动恢复。
    paused = _worldboss_zhaixing_skip(cfg)
    if paused:
        return paused
    sec = cfg.worldboss or {}
    summon_min = int(sec.get("summon_min_sec", 1800) or 1800)
    attempt_min = int(sec.get("attempt_min_sec", 600) or 600)
    summon_max = int(sec.get("summon_max", 24) or 24)
    summon_max_wait = int(sec.get("summon_max_wait_sec", 1800) or 1800)
    day = time.strftime("%Y-%m-%d")
    data = state.data.setdefault("worldboss", {})
    if data.get("day") != day:
        data.update(day=day, alive=None, ticks=0, dead_at=None, summon_at=None,
                    unclear_streak=0, quota_used=None, quota_total=None,
                    quota_full_seen=False, group_retry=0,
                    rotation_active=False, rotation_queue=[])
    att = data.setdefault("attacks", {})
    if att.get("day") != day:
        att = data["attacks"] = {"day": day, "count": 0}
    now = time.time()

    alive = data.get("alive")
    dead_at = data.get("dead_at")

    # 秘境赶路插的一轮（用户 2026-12-16「赶路时发世界boss技能，不要等待」）：
    # 跳过「状态」查询与「世界boss」探测的等待，直接把技能连发出去，靠技能回复
    # 判断 boss 存活/击杀/不在本群。只有「明确已死且仍在召唤冷却中」才跳过——
    # 那种情况发技能只是空发；状态未知（alive=None）也照发，不再先探测等一轮。
    travel = bool(_worldboss_travel_ctx.get(False))
    if travel:
        # 赶路轮不轻信缓存的 alive / 召唤冷却：alive=False 往往是本群击杀后、或「各群
        # 暂时都没 boss」时记下的陈旧状态，但别人随时可能召唤出活 boss（用户 2026-12-16：
        # 世界boss 可切群打，且当前群 boss 没死）。信任陈旧状态会陷入「越等越不探测、
        # 状态越旧」的死循环——明明天前群 boss 活着却判成已死。直接发技能，用回复判定
        # 真实状态：本群活则命中；不在本群/已死则由技能回执触发切回 boss 群或跨群轮换，
        # 而不是干等自己的召唤冷却。
        # 2026-12-19：上一轮已确认各群都没有可打 Boss 且放下 need_summon 时，赶路轮
        # 也不该再盲发一轮空技能，交给下面的 summon 分支先发「世界boss」。
        alive = not bool(int(data.get("need_summon") or 0))

    if alive:
        ticks = int(data.get("ticks") or 0) + 1
        data["ticks"] = ticks
        heal_below = float(sec.get("heal_below_ratio", 0.5) or 0.5)
        heal_cd = int(sec.get("heal_cd_sec", 600) or 600)
        # 2026-11-23：一轮世界boss 要「查状态→可能回血→连发 4 技能→收回复」，
        # 点了停止后不再往下打，避免按钮按了还在发 boss#a/q/w/e。
        if _stopped():
            return {"status": "stopped", "why": "已点停止"}
        # 每轮先查「状态」：血量低先回血，顺带记游戏进攻额度。已确认满额时
        # 不再查状态也不发技能，避免后续 OCR 抖动把门禁重新放开。
        total = int(data.get("quota_total") or summon_max)
        used = data.get("quota_used")
        if data.get("quota_full_seen") or (used is not None and int(used) >= total):
            data["quota_full_seen"] = True
            state.save()
            return {"status": "skipped",
                    "why": "今日世界BOSS已进攻 %s/%s，停止发技能"
                           % (used if used is not None else total, total)}
        # 赶路轮不等「状态」查询（20 秒）：status=None 时配额解析与回血自然跳过，
        # 进攻额度沿用缓存的 quota_full_seen / quota_used 门禁，不会超发。
        status = None if travel else _query_reply(
            cfg, win, scale, "状态",
            accept=lambda b: "血" in b or "生命" in b or "进攻" in b or "召唤" in b,
            timeout=20, changed=False)
        quota = parse_boss_quota(status or "")
        if quota:
            was_full = bool(data.get("quota_full_seen"))
            data["quota_used"], data["quota_total"] = quota
            if quota[0] >= quota[1]:
                data["quota_full_seen"] = True
                state.save()
                if not was_full:
                    record(cfg, "worldboss_quota", used=quota[0], total=quota[1],
                           reason="今日进攻已达上限，停止技能攻击")
                return {"status": "skipped",
                        "why": "今日世界BOSS已进攻 %d/%d，停止发技能" % quota}
        hp = parse_hp(status or "")
        if hp and hp[0] < hp[1] * heal_below and now >= float(data.get("heal_cast") or 0):
            _query_reply(cfg, win, scale, "回血", accept=lambda b: True, timeout=20)
            data["heal_cast"] = now + heal_cd
            state.save()
            record(cfg, "worldboss_heal", hp=list(hp), raw=(status or "")[:200])
        # 技能连发（用户 2026-11-25 改）：秘境+世界boss 共用冷却池（同一组
        # 技能），到点的 e>w>q 连发，a（神威斩）无 CD 每轮必发；争霸/乱斗
        # 各用自己的池，不进这里。连发后统一读一次回复判击杀/轮回boss 红线，
        # 再用面板真实 CD 覆盖本地兜底——CD 一过下一轮就能四个技能全发。
        data["ticks"] = ticks
        if _stopped():
            return {"status": "stopped", "why": "已点停止"}
        # 状态查询期间摘星可能刚好启动；连发前再查一次，不能抢共用技能冷却。
        paused = _worldboss_zhaixing_skip(cfg)
        if paused:
            return paused
        ready_keys, cooling = _worldboss_skills_ready(state, cfg, ("e", "w", "q"), now=now)
        order = [k for k in ("e", "w", "q") if k in ready_keys] + ["a"]
        cmds = ["boss#" + k for k in order]
        pre = _pre_sky_block(cfg, win)
        sends = _burst_send(cfg, win, scale, cmds)
        blob = _collect_burst_replies(cfg, win, pre, want=len(cmds),
                                      accept=_is_worldboss_attack_reply)
        not_in_group = parse_boss_not_in_group(blob or "")
        # 「需在召唤它的群内战斗」表示技能根本没放出来，不能写入共用冷却池；
        # 否则当轮召唤成功后，e/w/q 仍会被本地兜底 CD 错误锁住。
        if not not_in_group:
            _mark_worldboss_skill_cd(state, cfg, order, now=now)
        # 技能冷却时间过了就可以打四个技能。游戏面板里的 cd:HH:MM:SS 是墙钟
        # 到点时刻（实测只差 20~90 秒），用真实到点时间覆盖本地兜底，「可用」
        # 的技能直接清共用池，下一轮即可 a/q/w/e 连发。争霸/乱斗不读写此池。
        cd_board = ({} if not_in_group else
                    _apply_worldboss_skill_board(state, cfg, blob, now=now))
        sent_cmds = [s["command"] for s in sends if s["ok"]]
        att["count"] += len(sent_cmds)
        state.save()
        hit = parse_boss_hit(blob) if blob else None
        # 面板解析出的游戏真实 CD（秒）写进台账，便于核对「CD 过了就四个技能」
        cd_left = {k: (round(v[1] - now, 1) if v[1] else "ready")
                   for k, v in (cd_board or {}).items()}
        record(cfg, "worldboss_attack", commands=sent_cmds, count=att["count"],
               parsed=hit, cooling=[k for k, _ in cooling], cd_left=cd_left,
               raw=blob[:300])
        # 2026-11-23 用户截图：本群没召唤 boss 时，boss#a/q 会被机器人回
        # 「世界 BOSS 需在召唤它的群内战斗，请回到该群使用 boss#a」。
        # 这不是战斗也不是击杀 → 标成「本群无 boss」，当轮立即发「世界boss」
        # 召唤；不能依赖下一 tick 的本地状态，否则状态被其他流程覆盖后会继续空发。
        if not_in_group:
            # 击杀后的跨群轮换中，被拒表示该群没有可打 Boss：直接续切下一群，
            # 不回切旧群，也不走「世界boss」查询/召唤。
            if data.get("rotation_active"):
                return _rotate_worldboss_group(cfg, win, scale, state, data, now,
                                               reason="not_in_group")
            # 2026-12-14 用户「秘境赶路怎么不做世界boss」：这句回执 = boss 活在
            # 别的群，不等于本群无 boss。先切回记下的 boss 群（默认群兜底）重打；
            # 2026-12-19 用户：仍被拒就「发世界boss 或者切换其他群发」——先把没试过的
            # 白名单群挨个切过去打，全都没有可打 Boss 再放下 need_summon 立刻召唤/查询。
            target = data.get("boss_group") or safety.default_target(cfg)
            if target and not data.get("group_retry"):
                data["group_retry"] = 1
                state.save()
                try:
                    _switch_to_boss_group(cfg, win, target)
                except Exception as exc:
                    record(cfg, "worldboss_group_retry", to=target, ok=False, why=str(exc)[:120])
                else:
                    record(cfg, "worldboss_group_retry", to=target, ok=True)
                    return _run_worldboss(cfg, win, scale, state)
            data["group_retry"] = 0
            current = _current_group_name() or target or ""
            tried = {g for g in (current, target) if g}
            queue = [g for g in _worldboss_rotation_targets(cfg, current) if g not in tried]
            if queue:
                data.update(rotation_active=True, rotation_queue=queue,
                            rotation_summon_on_empty=True)
                state.save()
                record(cfg, "worldboss_not_in_group", why="回到boss群仍被拒，切换其他群寻找",
                       to=queue[0], raw=(blob or "")[:200])
                return _rotate_worldboss_group(cfg, win, scale, state, data, now,
                                               reason="not_in_group")
            data.update(alive=None, dead_at=None, need_summon=1)
            state.save()
            record(cfg, "worldboss_not_in_group", why="回到boss群仍被拒，下轮发世界boss召唤",
                   raw=(blob or "")[:200])
            return {"status": "sent", "why": "回到boss群仍被拒，下轮重新探测并召唤世界boss"}
        if hit and hit.get("status") == "dead":
            # 2026-12-17：本群击杀后先原地发一次「世界boss」。已有/新召唤 Boss
            # 就原地续打；明确召唤冷却才跨群用技能寻找其他存活 Boss。
            _mark_boss_group(data)
            current = data.get("boss_group") or _current_group_name()
            data.pop("rotation_summon_on_empty", None)
            data.update(alive=False, group_retry=0, dead_at=now, summon_at=None,
                        rotation_active=False, rotation_queue=[],
                        last_summon_try=now)
            state.save()
            record(cfg, "worldboss_killed", group=current)
            summon_blob = _query_reply(
                cfg, win, scale, "世界boss",
                accept=lambda b: any(k in b for k in
                                     ("boss", "魔王", "击杀", "冷却", "召唤", "进行中")),
                timeout=20, changed=False)
            summon_status = classify_boss_status(summon_blob or "")
            record(cfg, "worldboss_probe", status=summon_status,
                   trigger="post_kill", raw=(summon_blob or "")[:300])
            if summon_status == "alive":
                data.update(alive=True, dead_at=None, summon_at=None, ticks=0,
                            unclear_streak=0, group_retry=0,
                            rotation_active=False, rotation_queue=[])
                _mark_boss_group(data)
                state.save()
                return _run_worldboss(cfg, win, scale, state)
            if summon_status == "dead":
                left = parse_boss_summon_left(summon_blob or "")
                data.pop("rotation_summon_on_empty", None)
                data["rotation_active"] = True
                data["rotation_queue"] = _worldboss_rotation_targets(cfg, current)
                if left is not None:
                    data["dead_at"] = None
                    data["summon_at"] = now + left + 5
                state.save()
                return _rotate_worldboss_group(cfg, win, scale, state, data, now,
                                               reason="post_kill_cooldown")
            data["alive"] = None
            state.save()
            return {"status": "sent", "probe": "unclear",
                    "why": "击杀后召唤回复读不到状态，下轮重探"}
        if hit and hit.get("status") == "alive":
            data["group_retry"] = 0
            data["rotation_active"] = False
            data["rotation_queue"] = []
            data.pop("rotation_summon_on_empty", None)
            data["dead_at"] = None
            data["summon_at"] = None
            _mark_boss_group(data)
            state.save()
            return {"status": "sent", "command": ",".join(sent_cmds),
                    "hp": hit.get("hp"), "count": att["count"]}
        # 无回复/读不到 boss 战内容（可能已死或刷屏被顶掉）→ 普通状态转查询重探；
        # 轮换中不能直接查询（可能触发召唤），下轮继续当前群，明确被拒后再续切。
        rotating = bool(data.get("rotation_active"))
        data["alive"] = True if rotating else None
        state.save()
        why = ("轮换群回复读不到，下轮继续当前群" if rotating else
               "技能连发后无回复，转查询重探" if not blob else "回复读不到boss战内容，转查询重探")
        return {"status": "sent", "command": ",".join(sent_cmds), "count": att["count"],
                "why": why}

    # 非存活：alive=False（已死等冷却）/ None（未知）→ 发「世界boss」查询/召唤
    # 2026-12-09：游戏回执给过具体剩余冷却（如「剩余1分23秒」）时按它到点重试，
    # 不再一律死等 summon_min；到点这一轮要绕过 attempt_min 节流立刻召唤。
    cd_ready = False
    summon_at = data.get("summon_at")
    if alive is False and summon_at:
        if now < float(summon_at):
            return {"status": "skipped",
                    "why": "召唤冷却中，约 %d 秒后重试" % max(1, round(float(summon_at) - now))}
        data["summon_at"] = None
        cd_ready = True
        state.save()
    if alive is False and dead_at and now - dead_at < summon_min:
        left_min = (summon_min - (now - dead_at)) / 60
        return {"status": "skipped", "why": "boss 已死，约 %.0f 分钟后可再召唤" % left_min}
    # 召唤/探测已达上限时使用长间隔；探测到 boss 存活后，攻击分支仍会检查
    # 今日进攻额度，24/24 时只停技能，不在这里误发 boss#a/q/w/e。
    throttle = attempt_min
    total = data.get("quota_total") or summon_max
    if data.get("quota_used") is not None and data["quota_used"] >= total:
        throttle = max(attempt_min, summon_max_wait)
    # 上一轮攻击收到「需在召唤它的群内战斗」→ 本群确实没 boss，跳过节流立刻召唤
    need_summon = bool(int(data.pop("need_summon", 0) or 0))
    last_try = data.get("last_summon_try")
    if last_try and not need_summon and not cd_ready and now - last_try < throttle:
        return {"status": "skipped", "why": "召唤查询 %.0f 秒前刚发过" % (now - last_try)}
    data["last_summon_try"] = now
    state.save()
    # 探测/召唤固定在 boss 群（记下的 boss_group，默认群兜底）：在榜单群查到
    # 「召唤冷却中」会把别处还活着的 boss 误判成本群冷却，一停就是半小时。
    probe_group = data.get("boss_group") or safety.default_target(cfg)
    cur_group = _current_group_name()
    if probe_group and cur_group and cur_group != probe_group:
        try:
            _switch_to_boss_group(cfg, win, probe_group)
        except Exception:
            pass  # 切不动就在当前群探，下次再试
    blob = _query_reply(cfg, win, scale, "世界boss",
                        accept=lambda b: any(k in b for k in ("boss", "魔王", "击杀", "冷却", "召唤", "进行中")),
                        timeout=20, changed=False)
    status = classify_boss_status(blob or "")
    record(cfg, "worldboss_probe", status=status, raw=(blob or "")[:300])
    if status == "alive":
        data["alive"] = True
        data["dead_at"] = None
        data["summon_at"] = None
        data["ticks"] = 0
        data["unclear_streak"] = 0
        data["group_retry"] = 0
        _mark_boss_group(data)
        state.save()
        return {"status": "sent", "probe": "alive", "why": "boss 存活，下轮开始攻击"}
    if status == "dead":
        left = parse_boss_summon_left(blob or "")
        if left is not None:
            # 游戏明确给出剩余冷却：按它到点重试（+5 秒缓冲），不再死等 30 分钟。
            data["alive"] = False
            data["dead_at"] = None
            data["summon_at"] = now + left + 5
            state.save()
            return {"status": "sent", "probe": "dead",
                    "why": "召唤冷却中，%d 秒后重试召唤" % (left + 5)}
        data["alive"] = False
        data["dead_at"] = now
        data["summon_at"] = None
        state.save()
        return {"status": "sent", "probe": "dead", "why": "boss 已死/冷却中，%.0f 分钟后召唤" % (summon_min / 60)}
    streak = int(data.get("unclear_streak") or 0) + 1
    data["unclear_streak"] = streak
    data["alive"] = None
    state.save()
    return {"status": "sent", "probe": "unclear", "streak": streak, "why": "召唤回复读不到状态"}


def _visible_paiwei_panel(cfg, win):
    """不发指令，直接从屏幕上现有的排位面板读榜单（2026-12-16）。

    实测机器人对「排位」的回复极慢（同一群里「状态」几秒就回，排位面板 60/150
    秒都等不到，往往十几分钟后才出现在屏上）。可屏幕上早有一块「名次/可选挑战」
    面板（用户手动查的，或上一轮查询的迟到回执），直接解析它比再发一条指令稳。
    取纵向最靠下（最新）的一块，且必须同时读出名次和可选目标才认。
    """
    lines = ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
    w = max(((l.x + l.w) for l in lines), default=1) or 1
    segs, buf, top = [], [], None
    for ln in lines:
        if ln.x > 0.55 * w:          # 右侧自己发的指令气泡，隔断
            if buf:
                segs.append((top or 0, "".join(buf)))
                buf, top = [], None
            continue
        if top is None:
            top = ln.y
        buf.append(ocr.normalize(ln.text))
    if buf:
        segs.append((top or 0, "".join(buf)))
    best = None
    for seg_top, text in segs:
        if ("名次" in text and "#" in text) or "可选挑战" in text:
            if best is None or seg_top > best[0]:
                best = (seg_top, text)
    if best is None:
        return ""
    parsed = parse_paiwei(best[1])
    if parsed.get("rank") and parsed.get("targets"):
        return best[1]
    return ""


def _mission_recent_busy(cfg, within=None):
    """秘境线程最近还在发指令 → 算「不空闲」，排位让路（用户 2026-12-16）。

    秘境跑在 webui 的独立线程里，调度拿不到它的 phase，只能看当天日志里最后
    一条 mission 事件的落点：within 秒内还在发（探索/技能/秘境查询）就当忙，
    静默超过 within 秒才轮到排位。秘境刷屏会把排位回执顶出消息区，所以这个让路
    是必须的；2026-12-16 实测秘境一天有 77 段 ≥2 分钟的空档，够排位凑满 5 人。
    """
    if within is None:
        within = float((cfg.paiwei or {}).get("mission_quiet_sec") or 120)
    path = os.path.join(cfg.state_dir, "logs", time.strftime("%Y%m%d") + ".jsonl")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 200000))
            tail = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return False
    for line in reversed(tail):
        if '"event": "mission"' not in line:
            continue
        try:
            ts = json.loads(line).get("ts") or ""
            when = time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))
        except (TypeError, ValueError):
            return False
        return (time.time() - when) < within
    return False


def _run_paiwei(cfg, win, scale, state):
    """排位挑战。

    2026-12-16 用户规则（本条为准，旧战力门槛已废）：
    - 目标 = 我的名次 - 20，直接挑战（可选区间最前面那一档，赢一场跳 20 名）；
      名次-20 不在列表里时退回可选列表里名次最靠前的一个；
    - 每场「可以发四个技能」：最多 4 次出手，技能按 a → q → w → e 轮换；
    - 输了立刻收手（实测阵亡后气血自动回满，无需药水，再砍也是送人头）；
    - 只在其他任务空闲时做（task.idle_only），05:00-19:45 窗口内跑。
    旧的战力筛选（max_power_ratio）只留在台账里做参考，不再拦截挑战。
    2026-12-15 的超时兜底保留：查角色/排位/出刀各自可配 timeout，角色读不出
    时复用当天缓存的战力（游戏机器人回复延迟可达 130 秒）。
    """
    sec = cfg.paiwei or {}
    skill = str(sec.get("skill") or "a")
    max_blows = int(sec.get("max_blows") or 5)
    daily_people = int(sec.get("daily_people") or 5)
    try:
        max_ratio = float(sec.get("max_power_ratio") or 1.0)
    except (TypeError, ValueError):
        max_ratio = 1.0
    max_ratio = max(1.0, max_ratio)
    try:
        role_timeout = int(sec.get("role_timeout_sec") or 60)
        board_timeout = int(sec.get("board_timeout_sec") or 60)
        blow_timeout = int(sec.get("blow_timeout_sec") or 45)
    except (TypeError, ValueError):
        role_timeout, board_timeout, blow_timeout = 60, 60, 45
    role_timeout = max(20, role_timeout)
    board_timeout = max(20, board_timeout)
    blow_timeout = max(15, blow_timeout)

    today_key = time.strftime("%Y-%m-%d")
    # attempts=1：回执晚到 120 秒时，等一次就够；多试一轮会把 SEND_LOCK 占满
    # 4 分钟，其他任务全被堵住。没等到下一轮（10 分钟后）再查。
    role = parse_role(_query_reply(cfg, win, scale, "角色",
                                   accept=lambda b: "等级" in b,
                                   timeout=role_timeout, changed=False, attempts=1))
    my_power = int(role.get("power") or 0)
    if my_power:
        if state is not None:
            state.data["paiwei_power"] = {"date": today_key, "power": my_power}
            state.save()
    else:
        # 角色面板没读到（多半是机器人排队、回复超时）：复用当天上次战力继续，
        # 避免因一次读取失败整轮放弃。无当天缓存才判失败。
        cached = (state.data.get("paiwei_power") if state is not None else None) or {}
        if cached.get("date") == today_key and int(cached.get("power") or 0):
            my_power = int(cached["power"])
        else:
            return {"status": "failed", "why": "角色回复读不出战力（且无当天战力缓存）"}

    # 2026-12-16：机器人对「排位」的回复极慢（60/150 秒都等不到，往往十几分钟
    # 后才到），而屏上通常已有一块排位面板（用户手动查的/上一轮迟到的回执）。
    # 先不发指令、直接读屏上面板；屏上没有才发「排位」查询，最多等 150 秒。
    blob = _visible_paiwei_panel(cfg, win)
    if blob:
        if state is not None:
            record_ledger(cfg, "paiwei", event="board_source", source="screen")
    else:
        # 机器人对「排位」的回执极慢（十几分钟），同步等待只会堵住 SEND_LOCK 还等
        # 不到。这里改成只发查询、8 秒就撤，回执照样落在群消息区；下一轮（10 分钟
        # 后）先读屏上面板，读到就开打。查询本身节流 8 分钟，避免刷屏。
        asked = (state.data.get("paiwei_board_ask") or {}) if state is not None else {}
        try:
            last_ask = float(asked.get("ts") or 0)
        except (TypeError, ValueError):
            last_ask = 0.0
        resp = ""
        ok_to_ask = asked.get("date") != today_key or time.time() - last_ask > 480
        if ok_to_ask:
            resp = _query_reply(cfg, win, scale, "排位", accept=lambda b: True,
                                timeout=8, changed=False, attempts=1)
        # 8 秒内就回来了（机器人不忙时）就直接用，别白等下一轮
        if resp and parse_paiwei(resp).get("rank"):
            blob = resp
        else:
            if ok_to_ask and state is not None:
                state.data["paiwei_board_ask"] = {"date": today_key, "ts": time.time()}
                state.save()
                record_ledger(cfg, "paiwei", event="board_ask")
            # 面板还没到屏上，但当天名次是已知的（上一轮读到的）：直接按「名次-20」
            # 出手，不再空等面板——用户 2026-12-16「没发技能啊」，出手比读榜重要。
            cached_rank = (state.data.get("paiwei_rank") or {}) if state is not None else {}
            if cached_rank.get("date") == today_key and int(cached_rank.get("rank") or 0) > 20:
                blob = "名次:%d" % int(cached_rank["rank"])
                if state is not None:
                    record_ledger(cfg, "paiwei", event="board_source", source="cache",
                                  rank=int(cached_rank["rank"]))
            else:
                return {"status": "sent",
                        "why": "屏上没有排位面板且无当天名次缓存，已发「排位」查询，等下一轮",
                        "my_power": my_power}
    board = parse_paiwei(blob) if blob else {"rank": None, "settled": False, "targets": []}
    if state is not None and board.get("rank"):
        state.data["paiwei_rank"] = {"date": today_key, "rank": int(board["rank"])}
    if state is not None:
        record_ledger(cfg, "paiwei", event="board", my_power=my_power,
                      max_power_ratio=max_ratio,
                      rank=board.get("rank"), settled=board.get("settled"),
                      targets=board.get("targets"), raw=blob[:400])
    if not blob:
        return {"status": "failed", "why": "排位查询无回复"}
    if board.get("settled"):
        return {"status": "skipped", "why": "今日已定榜（20:00 后），明日 0 点继续", "rank": board.get("rank"), "my_power": my_power}
    if board.get("rank") is None:
        return {"status": "skipped", "why": "榜单读不出我的名次", "my_power": my_power}

    # 用户 2026-12-16：不再按战力筛，直接挑战「我的名次 - 20」（可选挑战区间
    # 最前面那一档，赢一场直接跳 20 名）；名次-20 不在列表里（榜尾不足 20 人）
    # 时退回可选列表里名次最靠前的一个。战力只记台账，不再当挑战门槛。
    # 用户 2026-12-16：打不过就「减 1」再挑战——目标从「名次-20」往自己方向退一档
    # （174 打不过 → 175 → 176 …），赢了清零，回到最靠前的一档。offset 存 state，
    # 跨轮次生效，避免同一档位反复送人头。
    try:
        offset = int((state.data.get("paiwei_offset") if state is not None else 0) or 0)
    except (TypeError, ValueError):
        offset = 0
    want = board["rank"] - 20 + max(0, offset)
    if board.get("rank"):
        want = max(1, min(want, board["rank"] - 1))
    by_rank = {t["rank"]: t for t in board["targets"]}
    target = by_rank.get(want)
    if target is None and board["targets"]:
        # 榜单里没有这一档：挑离目标最近的一档（不再总是退回最前面那档）
        target = min(board["targets"], key=lambda t: abs(t["rank"] - want))
    if target is None and board.get("rank") and board["rank"] > 20:
        # 榜单只读到名次、没有可选列表：按「名次-20」盲打（名次规则由游戏校验）
        target = {"rank": want}
    if target is None:
        return {"status": "skipped", "why": "榜单里没有可挑战的目标", "rank": board["rank"]}

    done = 0
    if state is not None:
        cur = state.data.get("paiwei_today") or {}
        if cur.get("date") == today_key:
            done = int(cur.get("people") or 0)
    if done >= daily_people:
        return {"status": "skipped", "why": "今日已挑战 %d 人（上限 %d）" % (done, daily_people)}

    # 「可以发四个技能」：每场最多 max_blows 次出手，技能默认 a → q → w → e 轮换；
    # 阵亡后先发「药水」补血再接着砍（用户 2026-12-16），每场只喝一次。
    skills = [str(s).strip().lower() for s in (sec.get("skills") or []) if str(s).strip()]
    skills = skills or ["a", "q", "w", "e"]
    blows = 0
    verdict = "undecided"
    for i in range(max_blows):
        cmd = "排位#%d#%s" % (target["rank"], skills[i % len(skills)])
        # accept 不能是 True：群里同时有秘境/财富/状态/世界boss播报，accept=True
        # 会把别人的面板当成本刀回执（2026-12-16 实测 4 刀全记成 unknown）。
        # 真实回执形如「======战斗详情======」「======排位结果====== ❌失败！」，
        # 用这两个强标记 + 战斗关键词判定。
        reply = _query_reply(
            cfg, win, scale, cmd,
            accept=lambda b: any(k in b for k in ("战斗详情", "排位结果", "排位", "排名",
                                                  "阵亡", "击败", "挑战")),
            timeout=blow_timeout)
        blows += 1
        verdict = classify_paiwei_reply(reply)
        if "不能挑战自己" in (reply or ""):
            # 用户 2026-12-17：回「❌ 不能挑战自己」说明上一轮其实打成功了——这个名次
            # 已经是我们自己。记名次、清零退档，重新发「排位」取榜，再按新名次-20 打。
            our_rank = int(target["rank"])
            if state is not None:
                state.data["paiwei_rank"] = {"date": today_key, "rank": our_rank}
                state.data["paiwei_offset"] = 0
                state.save()
                record_ledger(cfg, "paiwei", event="already_own_rank", rank=our_rank)
            fresh = _visible_paiwei_panel(cfg, win)
            if not fresh:
                fresh = _query_reply(cfg, win, scale, "排位", accept=lambda b: True,
                                     timeout=8, changed=False, attempts=1)
            fresh_rank = int(parse_paiwei(fresh).get("rank") or 0) if fresh else 0
            fresh_rank = fresh_rank or our_rank
            if state is not None:
                state.data["paiwei_rank"] = {"date": today_key, "rank": fresh_rank}
            verdict = "win"
            better = fresh_rank - 20 + max(0, offset)
            better = max(1, min(better, fresh_rank - 1)) if fresh_rank > 1 else 0
            if better and better != target["rank"]:
                target = {"rank": better}
                if state is not None:
                    record_ledger(cfg, "paiwei", event="retarget", rank=better)
                continue
            break
        if state is not None:
            record_ledger(cfg, "paiwei", event="blow", target_rank=target["rank"],
                          target_name=target.get("name"), blow=i + 1, verdict=verdict,
                          raw=reply[:200])
        if verdict == "win":
            if state is not None:
                state.data["paiwei_offset"] = 0      # 赢了回到最靠前的一档
            up = re.search(r"第(\d+)名", reply or "")
            if up and state is not None:
                state.data["paiwei_rank"] = {"date": today_key, "rank": int(up.group(1))}
            break
        # 输了就收手：真实回执「你已阵亡，气血已自动回满 / 防守方回满，排名不变」，
        # 药水多余，继续砍也是送人头。下一轮目标退一档（偏移 +1，最多退到名次-1）。
        if verdict == "lose":
            if state is not None:
                state.data["paiwei_offset"] = min(19, max(0, offset) + 1)
                state.save()
            break
    done += 1
    if state is not None:
        state.data["paiwei_today"] = {"date": today_key, "people": done}
        state.save()
    result = {"rank": target["rank"], "name": target.get("name"),
              "blows": blows, "verdict": verdict}
    return {"status": "sent", "my_power": my_power, "rank": board["rank"],
            "target": target["rank"], "results": [result]}


# 静默时段跳过日志限频（2026-12-17 日志复盘）：好运气一晚上刷了 471 条一模一样的
# 「skipped_quiet 01:00-08:00」，日志全部上传，纯噪声。同任务同时段 10 分钟一条。
_QUIET_LOG_LAST = {}
QUIET_LOG_EVERY_SEC = 600


def _record_quiet_skip(cfg, task, span):
    key = (task, span)
    now = time.time()
    if now - float(_QUIET_LOG_LAST.get(key) or 0) < QUIET_LOG_EVERY_SEC:
        return
    _QUIET_LOG_LAST[key] = now
    record(cfg, "skipped_quiet", task=task, span=span)


def execute_spend(cfg, state, task, execute, reason=""):
    """花钻任务：属性查询 → 钻石门槛 → 寻宝召唤+自动打 / 摘星斩杀线扫荡。"""
    name = task["name"]
    sec = cfg.raw.get("spend") or {}
    min_diamonds = int(sec.get("min_diamonds", 150000) or 150000)
    kind = task["spend"]

    quiet = safety.in_quiet_hours(cfg)
    if quiet:
        _record_quiet_skip(cfg, name, quiet)
        return {"task": name, "status": "skipped", "why": "静默时段 %s" % quiet}
    try:
        safety.check_daily_limit(cfg, state)
    except safety.GuardError as exc:
        record(cfg, "halted_limit", task=name, reason=str(exc))
        return {"task": name, "status": "halted", "why": str(exc)}

    win, img, scale = prepare(cfg, state)
    try:
        info, img = _ensure_chat(cfg, win, name, img)
    except safety.WeChatLoggedOut as exc:
        # 微信退出登录：不截图/不记 guard_wrong_chat，挂起与告警已由 _note_logged_out 处理
        return {"task": name, "status": "refused", "why": str(exc)}
    except safety.GuardError as exc:
        path = snapshot(cfg, win, "wrong-chat")
        record(cfg, "guard_wrong_chat", task=name, reason=str(exc), shot=path)
        return {"task": name, "status": "refused", "why": str(exc), "shot": path,
                "hint": "标题区识别为空时：确认微信窗口在前台且未被其他窗口遮挡；用 doctor 自检校准 regions.title"}

    if not execute:
        record(cfg, "dry_run", task=name, spend=kind, title=info["title_text"])
        return {"task": name, "status": "dry-run", "spend": kind, "reason": reason}

    blob = _query_reply(cfg, win, scale, "属性", accept=lambda b: "钻石" in b and "闪避" in b)
    stats = parse_stats(blob)
    diamonds = stats.get("钻石", 0)
    state.data["stats"] = {"diamonds": diamonds, "at": time.time()}
    state.save()
    if not blob:
        return {"task": name, "status": "failed", "why": "属性查询无回复"}
    record(cfg, "spend_check", task=name, diamonds=diamonds, min=min_diamonds)
    if diamonds < min_diamonds:
        record(cfg, "spend_skip", task=name, diamonds=diamonds, min=min_diamonds)
        return {"task": name, "status": "skipped", "why": "钻石 %d < 门槛 %d" % (diamonds, min_diamonds)}

    if kind == "treasure":
        out = _spend_treasure(cfg, win, scale, int(sec.get("treasure_count", 50) or 50))
    elif kind == "zhaixing":
        out = _spend_zhaixing(cfg, win, scale, stats, yao=("妖族" in blob))
    else:
        return {"task": name, "status": "failed", "why": "未知 spend 类型 %r" % kind}

    if out.get("status", "").startswith("sent"):
        state.mark_fired(name)
        state.consume_slot(task)
    record(cfg, "spend_result", task=name, diamonds=diamonds, **out)
    return {"task": name, "diamonds": diamonds, **out}


def archive_liujie_board(cfg, state, task, blob, shot, now=None, winner_hint=None,
                         command=None, source="board"):
    """把一张六界榜单原文归档成一场争霸：写 liujie_last / 判输赢 / 记台账。

    「发指令读回复」和「被动收集别人发的榜单」两条来源共用这一段，保证不管
    榜单是自己查回来的还是从群里收集的，判输赢/档位/台账口径完全一致。
    source 写进 round 台账，便于控制台/诊断区分榜单来源。
    """
    ranked = parse_liujie_board(blob)
    first = board_first(ranked)
    now_dt = now or datetime.now()
    name = task["name"]
    if ranked:
        state.data["liujie_last"] = {
            "date": now_dt.strftime("%Y-%m-%d"),
            "ranked": ranked,
            "first": first,
            "at": time.time(),
        }
        state.data["liujie_last_winner"] = {
            "faction": first["faction"],
            "name": first["name"],
            "score": first["score"],
            "ts": now_dt.isoformat(timespec="seconds"),
            "date": now_dt.strftime("%Y-%m-%d"),
            "at": time.time(),
            "source": "board",
        }
    bet = state.data.get("liujie_bet") or {}
    bet_info = {
        "faction": bet.get("faction"),
        "name": FACTION_FULL.get(bet.get("faction"), ""),
        "amount": bet.get("amount"),
        "strategy": bet.get("strategy"),
        "effective": bet.get("effective"),
        "date": bet.get("date"),
        "slot": bet.get("slot"),
        "round_id": bet.get("round_id"),
        "race": bet.get("race"),
        "race_peer_avoid": bool(bet.get("race_peer_avoid")),
    }
    # 2026-11-25 用户改「每场榜单都判输赢、输了直接降 100 万」：
    # 09:50/11:50…21:50 每张榜与当天押的阵营比一次，赢升档/输清零，下一场立即生效。
    # 同一张榜单可能被「被动收集」和「自己发指令」两条路各归档一次，用签名 +
    # 已结算榜单记录去重（同一天同一张榜只结算一次），避免重复升降档。
    # 2026-12-13：去重记录落本机 liujie_board.json（day+sig），同一张榜被
    # 「被动收集」和「自己发指令」各归档一次时只结算一次。
    sig = board_signature(ranked)
    settled = state.data.get("liujie_scored_boards") or {}
    day_str = now_dt.strftime("%Y-%m-%d")
    if settled.get("date") != day_str:
        settled = {"date": day_str, "sigs": []}
    sig_list = [list(x) for x in sig]
    sig_text = json.dumps(sig_list, ensure_ascii=False)
    settled_sigs = [list(x) for x in (settled.get("sigs") or [])]
    scored = None
    if ranked and bet.get("faction") and sig_list and sig_list not in settled_sigs:
        scored = "win" if bet["faction"] == ranked[0]["faction"] else "lose"
        state.data["liujie_last_result"] = scored
        settle = ledgerdb.liujie_settle(
            cfg, day_str, sig_text, scored,
            next_tier=lambda cur: _next_tier_from(
                liujie_stake_tier(state) if cur is None else cur, scored),
            faction=bet.get("faction"), winner=(first or {}).get("faction"),
        )
        if settle is None:
            # 台账不可写（目录只读等）：直接按 state 判档
            _set_stake_tier(state, liujie_next_stake_tier(state, scored))
        else:
            if settle.get("tier") is not None:
                _set_stake_tier(state, settle["tier"])
            if not settle.get("claimed"):
                record(cfg, "liujie_board_shared", task=name, scored=scored,
                       tier=settle.get("tier"), sig=sig_text[:200],
                       why="这张榜已在台账里结算过，本机只同步档位")
        settled_sigs.append(sig_list)
        state.data["liujie_scored_boards"] = {"date": day_str, "sigs": settled_sigs}
    state.save()
    record_liujie(cfg, event="round", task=name,
                  command=command if command is not None else task_command(cfg, task, state),
                  source=source,
                  winner_hint=winner_hint if winner_hint is not None else parse_winner_hint(blob),
                  ranked=ranked, first=first, scored=scored, bet=bet_info,
                  stake_low=bool(state.data.get("liujie_stake_low")),
                  stake_tier=liujie_stake_tier(state), blob=blob, shot=shot)
    if scored:
        mult = float((cfg.liujie or {}).get("reward_multiplier") or LIUJIE_REFUND_X)
        bet_amt = int(bet_info.get("amount") or 0)
        record_liujie(cfg, event="result", task=name,
                      winner=(first or {}).get("faction"),
                      winner_name=(first or {}).get("name"),
                      bet=bet_info, result=scored,
                      amount=bet_info.get("amount"),
                      refund=int(bet_amt * mult) if scored == "win" else 0,
                      multiplier=mult,
                      stake_low=bool(state.data.get("liujie_stake_low")),
                      stake_tier=liujie_stake_tier(state))
        settle_liujie_race(cfg, state, bet_info, scored, now=now_dt)
    if first:
        record(cfg, "liujie_first", task=name, faction=first["faction"],
               name=first["name"], score=first["score"],
               next_support_exclude=first["name"])
    return {"ranked": ranked, "first": first, "scored": scored}


def _execute_jiuzhou_directive(cfg, win, scale, state, task, now, name, text):
    """随机发送「九州#N」：确认后写回目标；回执显示本周锁死则立即排除并改派。"""
    target = parse_jiuzhou_target(text)
    try:
        reply = _query_reply(cfg, win, scale, text,
                             accept=_jiuzhou_travel_accept(cfg),
                             timeout=15, changed=False, attempts=1)
    except act.ActError as exc:
        act.release_all()
        path = snapshot(cfg, win, "act-fail")
        record(cfg, "act_failed", task=name, reason=str(exc), shot=path)
        data = _jiuzhou_day_state(state, now.strftime("%Y-%m-%d"))
        data["target"] = None
        state.save()
        record_ledger(cfg, "jiuzhou", event="directive_failed", task=name,
                      cmd=text, reason=str(exc))
        return {"task": name, "status": "failed", "why": str(exc), "shot": path}
    locked = parse_jiuzhou_locked(reply)
    reroll_reply = ""
    if locked:
        new_target, reroll_reply = _jiuzhou_handle_locked(
            cfg, win, scale, state, locked, why="随机指路", now=now)
        data = _jiuzhou_day_state(state, now.strftime("%Y-%m-%d"))
        if not new_target:
            data["target"] = None
            state.save()
            state.mark_fired(name)
            state.consume_slot(task)
            path = snapshot(cfg, win, "after-" + name)
            record(cfg, "sent", task=name, command=text, verified="ocr",
                   confirm={"ok": True}, shot=path)
            return {"task": name, "status": "sent", "command": text,
                    "target": None, "rerolled": False,
                    "reply": (reply or "")[:120],
                    "why": "本周九州已全部锁死或改派失败"}
        target = new_target
        if not _jiuzhou_travel_started(reroll_reply, target):
            _jiuzhou_travel_to(cfg, win, scale, state, data, target,
                               why="锁死改派")
            target = data.get("target")
    else:
        data = _jiuzhou_day_state(state, now.strftime("%Y-%m-%d"))
        if target != data.get("target"):
            data["travel_at"] = 0
        data["target"] = target
        state.save()
        record_ledger(cfg, "jiuzhou", event="directive", cmd=text, target=target)
    state.mark_fired(name)
    state.consume_slot(task)
    path = snapshot(cfg, win, "after-" + name)
    record(cfg, "sent", task=name, command=text, verified="ocr",
           confirm={"ok": True}, shot=path)
    return {"task": name, "status": "sent", "command": text,
            "target": target, "reply": (reply or "")[:120],
            "locked": locked}


def execute_task(cfg, state, task, execute, reason="", now=None):
    # 发送锁不下在这里：世界boss 等长 routine 一整轮要几分钟，整轮持锁会把
    # 其他任务全堵住。锁下放到每个「发指令+读回复」事务（_query_reply/_send_plain/
    # 普通任务的发送段），各任务线程在事务之间可以交错，谁都不独占
    is_zhaixing = task.get("routine") == "zhaixing_tower"
    if is_zhaixing:
        _zhaixing_task_running.set()
    token = _task_group_ctx.set(task)
    result = None
    try:
        result = _execute_task(cfg, state, task, execute, reason, now)
        return result
    finally:
        if is_zhaixing:
            _zhaixing_task_running.clear()
        _task_group_ctx.reset(token)
        # 每轮结束（含 skipped/failed）都把当日次数刷进本机台账：既保证计数最新，
        # 也当心跳用——控制台看到 updated_at 还在动就说明这台实例活着。
        _sync_counter(cfg, state, task)
        # 再把本轮结论（sent/skipped/refused + why）写一条到台账，才能
        # 分辨「任务没被调度」还是「调度了但被拦」，别再靠猜。
        _note_task_result(cfg, task, result)


def _execute_task(cfg, state, task, execute, reason="", now=None):
    # 调度循环 / 网页「立即执行」都不传 now；在这里统一补成 datetime。
    # 六界应援分支要 now.strftime 记当日押注，None 会抛 AttributeError，
    # 2026-11-21 18:00 就因此把整个调度线程带停过（sched_crash）。
    now = now or datetime.now()
    name = task["name"]
    if _stopped():
        record(cfg, "stopped", task=name)
        return {"task": name, "status": "stopped", "why": "已点停止"}
    if task.get("routine") == "worldboss":
        paused = _worldboss_zhaixing_skip(cfg)
        if paused:
            paused["task"] = name
            return paused
    # 乱斗时段让路（用户 2026-11-28）：19:00 起先打乱斗，别的任务不跟它抢窗口
    # 和技能冷却；乱斗散场（routine 写 halt）后自动恢复，不影响 19:30 之后的安排。
    block = _luandou_priority_block(cfg, state, name)
    if block:
        state.consume_slot(task)
        record(cfg, "luandou_priority", task=name)
        return {"task": name, "status": "skipped", "why": block}
    # 花钻任务走独立门禁流程（属性→钻石门槛），指令在流程内构造，不走禁发名单
    if task.get("spend"):
        return execute_spend(cfg, state, task, execute, reason)
    text = task_command(cfg, task, state)
    if task.get("jiuzhou_random") and not text:
        state.mark_fired(name, count=False)
        record(cfg, "jiuzhou", action="all_locked", task=name,
               why="本周九州已全部锁死，暂停随机指路")
        record_ledger(cfg, "jiuzhou", event="all_locked", task=name,
                      locked=_jiuzhou_locked_states(state))
        return {"task": name, "status": "skipped",
                "why": "本周九州已全部锁死，暂停随机指路"}

    # 摘星楼爬塔（用户 2026-11-26 明确要自动化）：指令在 routine 内构造，
    # forbidden 里的「进入#摘星楼」是给散任务用的兜底，这里按任务名放行。
    # 扫荡摘星/确认扫荡仍在禁发名单里，不会被这条带出去（扫荡走 spend 门禁）。
    # 凌晨轮回流水线（用户 2026-11-26）：「轮回boss#N」「兑换#1」也在禁发名单，
    # 但用户明确授权自动发，同理按 routine 放行（只放行这三个固定 routine）。
    allow_forbidden = task.get("routine") in ("zhaixing_tower", "lunhui_boss", "equip_strengthen")
    forbidden_hit = None if allow_forbidden else next(
        (p for p in cfg.forbidden if ocr.normalize(text).startswith(ocr.normalize(p))), None)
    if forbidden_hit:
        state.consume_slot(task)
        record(cfg, "guard_forbidden", task=name, command=text, prefix=forbidden_hit)
        return {"task": name, "status": "refused", "why": "指令命中禁发名单 %r（消耗钻石/轮回石），必须本人手动触发" % forbidden_hit}

    # 世界boss 等 24 小时任务带 ignore_quiet，静默时段也不停
    quiet = None if task.get("ignore_quiet") else safety.in_quiet_hours(cfg, now)
    if quiet:
        _record_quiet_skip(cfg, name, quiet)
        return {"task": name, "status": "skipped", "why": "静默时段 %s" % quiet}
    try:
        safety.check_daily_limit(cfg, state)
    except safety.GuardError as exc:
        record(cfg, "halted_limit", task=name, reason=str(exc))
        return {"task": name, "status": "halted", "why": str(exc)}

    # 周常活动日门禁：网页「立即执行」/命令行手动触发也要拦，防发错日子。
    # 常规调度里 State.due 已经静默过滤，这里只做兜底。
    weekdays = task.get("weekdays")
    if weekdays is not None:
        wd = (now or datetime.now()).weekday()
        if wd not in [int(x) for x in weekdays]:
            record(cfg, "weekday_skip", task=name, weekday=wd, weekdays=weekdays)
            return {"task": name, "status": "skipped",
                    "why": "今天不是活动日（weekday=%d，仅 %s）" % (wd, weekdays)}

    # 活动时段门禁：六界争霸等只在指定时段内发（争霸#a 单数点窗口见配置）
    if task.get("window") and not in_time_spans(task["window"], now):
        state.consume_slot(task)
        record(cfg, "window_skip", task=name, window=task["window"])
        return {"task": name, "status": "skipped", "why": "不在活动时段 %s" % task["window"]}

    win, img, scale = prepare(cfg, state)
    try:
        info, img = _ensure_chat(cfg, win, name, img)
    except safety.WeChatLoggedOut as exc:
        # 微信退出登录：不截图/不记 guard_wrong_chat，挂起与告警已由 _note_logged_out 处理
        return {"task": name, "status": "refused", "why": str(exc)}
    except safety.GuardError as exc:
        path = snapshot(cfg, win, "wrong-chat")
        record(cfg, "guard_wrong_chat", task=name, reason=str(exc), shot=path)
        return {"task": name, "status": "refused", "why": str(exc), "shot": path,
                "hint": "标题区识别为空时：确认微信窗口在前台且未被其他窗口遮挡；用 doctor 自检校准 regions.title"}

    if not execute:
        record(cfg, "dry_run", task=name, command=text, title=info["title_text"])
        return {
            "task": name,
            "status": "dry-run",
            "command": text,
            "title": info["title_text"],
            "reason": reason,
        }

    if task.get("jiuzhou_random"):
        return _execute_jiuzhou_directive(cfg, win, scale, state, task, now, name, text)

    # 六界应援前先发「我的阵营」核实本轮是否已应援（用户 2026-11-20：可追加
    # 不可换阵，防双押）；回复读不出就不押——不占时点，本分钟内后续 tick 重查。
    # 2026-11-21 用户改「双数点自动应援」：已应援就追加同阵营 append_amount，
    # 每天累计押注超 daily_budget 就停（防金币烧干）。
    if task.get("liujie_action") == "support":
        lj = cfg.liujie or {}
        # 2026-11-23 用户新规则：应援前先发「六界应援」读实时应援榜；
        # 首场从榜单第 2~5 名随机挑，后续场剔除上一场六界榜单第一名再随机。
        # 读不出榜就回退到旧的确定性预测/兜底阵营，绝不让这一条查询卡住应援。
        support_ranked = []
        if (liujie_strategy(cfg, state, resolve_auto=False) != "race"
                and lj.get("use_support_board", True) is not False):
            try:
                sblob = _query_reply(cfg, win, scale, "六界应援",
                                     accept=lambda b: "应援" in b and ("亿" in b or "万" in b),
                                     timeout=20, changed=False)
                support_ranked = parse_support_board(sblob)
                record_liujie(cfg, event="support_board", task=name,
                              ranked=support_ranked, blob=sblob)
            except act.ActError as exc:
                record(cfg, "act_failed", task=name, reason="查六界应援榜失败：%s" % exc)
        board_picked = False
        is_first_today = state.task_sent_today(name, now.timestamp()) == 0
        try:
            blob = _query_reply(cfg, win, scale, "我的阵营",
                                accept=lambda b: "应援" in b or "阵营" in b,
                                timeout=20, changed=False)
        except act.ActError as exc:
            record(cfg, "act_failed", task=name, reason=str(exc))
            return {"task": name, "status": "failed", "why": "查我的阵营失败：%s" % exc}
        st = parse_support_reply(blob)
        record_liujie(cfg, event="support_check", task=name, status=st, blob=blob,
                      cumulative=parse_support_cumulative(blob))
        lj = cfg.liujie or {}
        day = now.strftime("%Y-%m-%d")
        day_bet = state.data.get("liujie_day_bet") or {}
        if day_bet.get("date") != day:
            day_bet = {"date": day, "total": 0}
        budget = int(lj.get("daily_budget") or 20000000)
        # 2026-11-25 用户：每一场应援都要参加、不能遗漏（手动停止除外）。
        # daily_budget 只留作台账里的「超额提示」，不再拦截发送——之前 12:00
        # 起预算到顶就跳过后面几场，正是「押了 7 场只中 1 场还漏场」的元凶之一。
        enforce_budget = bool(lj.get("enforce_daily_budget", False))

        def over_budget(amount):
            return enforce_budget and int(day_bet.get("total") or 0) + amount > budget

        strategy = liujie_strategy(cfg, state)
        effective = strategy
        regime = None
        race_info = None
        race_bet = None
        race_pred = None
        race_peer_changed = False
        slot = now.strftime("%H:%M")
        round_id = day + "#" + slot
        if strategy == "race":
            race_info = liujie_race_selection(cfg, state)
            effective = race_info["strategy"]
        elif strategy == "adaptive":
            regime = liujie_regime(cfg, state=state)
            effective = regime["effective"]
        configured_strategy = liujie_strategy(cfg, state, resolve_auto=False)
        loss_switch = liujie_loss_switch(cfg, strategy=configured_strategy)
        if loss_switch["active"]:
            effective = loss_switch["effective"]
        # 只有 avoid 才需要榜首做「硬门禁」；follow 时 winner 留空（否则会拦下正确押注）
        winner = liujie_last_winner(state) if effective == "avoid" else None
        allow_append = st == "supported" and lj.get("skip_winner_on_append", True) is False

        if race_info and st != "supported":
            race_bet = dict(race_info)
            race_bet.update({"round_id": round_id, "slot": slot})
            race_pred = predict_next_support(cfg, state, peer=[])
            base_faction = race_pred.get("faction")
            race_peers = peer_excluded(cfg, now)
            if base_faction in race_peers:
                adjusted = predict_next_support(cfg, state, peer=race_peers)
                if adjusted.get("faction") != base_faction:
                    race_pred = adjusted
                    race_peer_changed = True
            text = race_pred["command"]
            effective = race_pred.get("effective_strategy") or effective
            board_picked = True
            record_liujie(cfg, event="race_pick", task=name, command=text,
                          faction=race_pred.get("faction"), strategy=effective,
                          champion=race_info["champion"],
                          next_challenger=race_info["next_challenger"],
                          role=race_info["role"], defenses=race_info["defenses"],
                          round_id=round_id, slot=slot)
            if race_peer_changed:
                record_liujie(cfg, event="race_peer_avoid", task=name,
                              race_strategy=effective, from_faction=base_faction,
                              faction=race_pred.get("faction"), peer=race_peers,
                              command=text, round_id=round_id, slot=slot)

        if st == "supported":
            faction = parse_support_faction(blob)
            if faction is None:
                # 2026-11-25 用户：阵营读不出也要押兜底，不能漏场。原规则「可追加
                # 不可换阵」在 OCR 读不出时会把整场丢掉；这里退到确定性预测阵营。
                pred = predict_next_support(cfg, state, peer=peer_excluded(cfg, now))
                faction = pred.get("faction") or str(lj.get("faction") or "妖族")[:1]
                effective = pred.get("effective_strategy") or effective
                record_liujie(cfg, event="append_fallback", task=name,
                              faction=faction, why="已应援但阵营读不出，按兜底阵营追加",
                              blob=blob, command="应援%s#%d" % (
                                  FACTION_FULL.get(faction, faction),
                                  int(lj.get("append_amount") or 1000000)))
            append_amount = (LIUJIE_RACE_AMOUNT if strategy == "race" else
                             int(lj.get("append_amount") or 1000000))
            if strategy == "race":
                effective = "append"       # 追加没有重选选手，不算该策略的纯样本
            if over_budget(append_amount):
                state.consume_slot(task)
                record_liujie(cfg, event="append_skip", task=name, why="预算到顶",
                              total=day_bet.get("total"))
                return {"task": name, "status": "skipped", "why": "今日应援预算 %s 已到顶，跳过" % budget}
            text = "应援%s#%d" % (FACTION_FULL[faction], append_amount)
            record_liujie(cfg, event="append_planned", task=name, command=text)
        elif st is None:
            # 2026-11-25 用户：读不出也照押兜底阵营，绝不漏场。先用预测定阵营；
            # 金额取当前档位（首押金额），后面按「未应援→首押」走正常发送。
            if race_pred is None:
                pred = predict_next_support(cfg, state, peer=peer_excluded(cfg, now))
                picked = pred.get("faction") or str(lj.get("faction") or "妖族")[:1]
                effective = pred.get("effective_strategy") or effective
                amount = liujie_effective_amount(cfg, state, strategy=strategy, regime=regime)
                text = "应援%s#%d" % (FACTION_FULL.get(picked, picked), amount)
            else:
                picked = support_faction_of(text)
            board_picked = True   # 预测已排除榜首，跳过下面的榜首硬门禁
            record_liujie(cfg, event="support_fallback", task=name, faction=picked,
                          why="我的阵营回复读不出，按兜底阵营首押", blob=blob, command=text)
        else:
            # 本轮未应援 → 首押。2026-12-19 按台账回测（近一周 23 场）：
            # 旧版「实时榜第 2~5 名随机」和「首场纯随机」压中率只有 ~23%（接近随机水平），
            # 改成统一走优化后的确定性预测打分（反热度 + 久未夺冠轮转 + 上期 2/4 名加权）。
            # 2026-11-23 用户：读得到对家（VM）当天的押注时，一律避开它押过的组，
            # 改用预测打分里剔除对家后的第一名——两台分开押。
            peer_factions = peer_excluded(cfg, now)
            follow_name = liujie_last_winner(state, cfg) if effective == "follow" else None
            if race_pred is not None:
                pass                       # 已锁定参赛策略，实时榜/随机不得覆盖
            elif peer_factions:
                pred = predict_next_support(cfg, state, peer=peer_factions)
                if pred.get("faction"):
                    text = pred["command"]
                    effective = pred.get("effective_strategy") or effective
                    board_picked = True     # 预测已剔除对家+上场榜首，跳过下面的榜首硬门禁
                record_liujie(cfg, event="peer_avoid", task=name, peer=peer_factions,
                              faction=pred.get("faction"), command=text,
                              picked_by=pred.get("reason"), path=peer_bet_path(cfg))
            elif effective == "follow" and follow_name:
                # A（用户 2026-11-23）：直接押上一场榜首。对家已押走时由
                # predict 自动退次优（peer 为空时不会触发剔除）。
                pred = predict_next_support(cfg, state, peer=[])
                if pred.get("faction"):
                    text = pred["command"]
                    effective = pred.get("effective_strategy") or effective
                    board_picked = True
                record_liujie(cfg, event="follow_winner", task=name,
                              winner=follow_name, faction=pred.get("faction"),
                              command=text, picked_by=pred.get("reason"),
                              stake_tier=pred.get("stake_tier"))
            elif lj.get("use_prediction", True) is not False:
                pred = predict_next_support(cfg, state, peer=peer_factions)
                if pred.get("faction"):
                    text = pred["command"]
                    effective = pred.get("effective_strategy") or effective
                    board_picked = True
                record_liujie(cfg, event="predict_pick", task=name,
                              faction=pred.get("faction"), command=text,
                              picked_by=pred.get("reason"), first=is_first_today,
                              winner=winner, ranked=support_ranked)
            else:
                # 旧路径（use_prediction: false 才走）：实时榜第 2~5 名随机 + 首场随机，
                # 按旧统计口径归入 off。
                if support_ranked:
                    picked = pick_board_faction(support_ranked, winner=winner,
                                                is_first=is_first_today)
                    if picked:
                        amount = liujie_effective_amount(cfg, state, strategy=strategy, regime=regime)
                        text = "应援%s#%d" % (FACTION_FULL[picked], amount)
                        effective = "off"
                        board_picked = True
                        record_liujie(cfg, event="support_board_pick", task=name,
                                      faction=picked, command=text, first=is_first_today,
                                      winner=winner, ranked=support_ranked)
                if is_first_today and not board_picked:
                    pool = [f for f in FACTION_FULL if f not in peer_factions] or list(FACTION_FULL)
                    picked = random.choice(pool)
                    amount = liujie_effective_amount(cfg, state, strategy=strategy, regime=regime)
                    text = "应援%s#%d" % (FACTION_FULL[picked], amount)
                    effective = "off"
                    board_picked = True
                    record_liujie(cfg, event="support_first_random", task=name, faction=picked,
                                  command=text, peer=peer_factions,
                                  why="当天第一场实时榜无可用候选，随机应援（不参考昨天）")
            m = re.match(r"应援(?:神|佛|道|巫|妖|龙)(?:族|教|界|阵营)?#(\d+)", text)
            if m and over_budget(int(m.group(1))):
                state.consume_slot(task)
                record_liujie(cfg, event="append_skip", task=name, why="预算到顶",
                              total=day_bet.get("total"))
                return {"task": name, "status": "skipped", "why": "今日应援预算 %s 已到顶，跳过" % budget}

        # 硬门禁（用户 2026-11-22）：最终要发的阵营不能是上一场榜单第 1 名。
        # 放在这里是因为 text 可能刚被上面的「追加同阵营」或实时榜挑选重写过；
        # skip_winner_on_append=false 时只放行追加；board_picked 已按新规则剔除过。
        # strategy=follow 时 winner 为 None（上面已按策略置空），这道门禁自然不生效。
        if not board_picked and winner and support_faction_of(text) == winner and not allow_append:
            state.consume_slot(task)
            record_liujie(cfg, event="support_skip_winner", task=name,
                          faction=winner, command=text, status=st)
            return {"task": name, "status": "skipped",
                    "why": "上一场榜单第 1 名是 %s，本次应援（含追加）按规则跳过" % FACTION_FULL[winner]}

    # 免费日常流水线（灵植园/副本/合欢魔主/装备升级）：多指令编排，纯金币
    if task.get("routine"):
        try:
            out = _run_routine(cfg, win, scale, task["routine"], state, task=task)
        except act.ActError as exc:
            act.release_all()
            path = snapshot(cfg, win, "act-fail")
            record(cfg, "act_failed", task=name, reason=str(exc), shot=path)
            return {"task": name, "status": "failed", "why": str(exc), "shot": path}
        # routine 返回 skipped（如打怪不在副本被拦）只记冷却不烧 daily_max 配额
        status = str(out.get("status") or "")
        count = status not in ("skipped", "failed")
        # 已有游戏真实次数时，不再叠加本地发送数；本轮回执已在 routine 内校准，
        # 未读到新回执则留给下一轮状态探测校准，避免虚增后提前触及 daily_max。
        if name == "daguai" and _daguai_game_progress(state):
            count = False
        state.mark_fired(name, count=count)
        # 2026-12-01：只有真正执行/确定了结果才占掉 at 时点。failed = 瞬时失败
        # （OCR 读不出、会话校验失败），不消耗时点，让宽限期内的下一 tick 重试；
        # 否则 08:25 一次「状态」读不出，当天的经验卡补货就永久丢了。
        if status != "failed":
            state.consume_slot(task)  # at 任务发送成功后占掉这个时点，同一分钟不再重发
        path = snapshot(cfg, win, "after-" + name)
        record(cfg, "routine", task=name, routine=task["routine"], shot=path, **out)
        return {"task": name, "status": "sent", "routine": task["routine"], "shot": path, **out}

    # 六界榜单：每个群短时间重复发同一指令会被限流不回复（用户 2026-11-24）。
    # 先被动收集群里别人刚发的榜单——屏幕上有就直接用，不再自己发指令；
    # 收集不到（没有别人的榜单，或与上一张完全相同）才回退到下面「发送+读回复」。
    if task.get("collect_recent_board") and not _stopped():
        collected = None
        try:
            vis_lines = ocr.recognize(
                capture.crop_ratio(capture.capture(win), cfg.region("messages")))
            collected = collect_recent_board(vis_lines, state=state)
        except Exception as exc:
            record(cfg, "board_collect_failed", task=name, reason=str(exc))
        if collected:
            cshot = snapshot(cfg, win, "collected-" + name)
            arch = archive_liujie_board(cfg, state, task, collected["blob"], cshot, now,
                                        winner_hint=parse_winner_hint(collected["blob"]),
                                        command=text, source="collected")
            state.mark_fired(name)
            state.consume_slot(task)
            record(cfg, "board_collected", task=name, command=text,
                   first=collected["first"], ranked=collected["ranked"],
                   shot=cshot, arch=arch)
            reply = {"blob": collected["blob"],
                     "winner_hint": parse_winner_hint(collected["blob"]),
                     "shot": cshot, "source": "collected", "archived": arch}
            return {
                "task": name,
                "status": "collected",
                "command": text,
                "reply": reply,
                "shot": cshot,
                "first": collected["first"],
            }

    # 「发指令+读回复」原子事务，与 _query_reply 同粒度：世界boss 线程的事务之间，
    # 其他任务可以插进来发自己的指令
    with act.SEND_LOCK:
        try:
            typed = act.type_into_composer(cfg, win, scale, text)
        except act.ActError as exc:
            act.release_all()
            path = snapshot(cfg, win, "act-fail")
            record(cfg, "act_failed", task=name, reason=str(exc), shot=path)
            return {"task": name, "status": "failed", "why": str(exc)}

        result = act.confirm_sent(cfg, win, scale, text, pasted=bool((typed or {}).get("verified")))
        if task.get("jiuzhou_random") and result.get("ok"):
            target = parse_jiuzhou_target(text)
            if target:
                data = _jiuzhou_day_state(state, now.strftime("%Y-%m-%d"))
                if target != data.get("target"):
                    data["travel_at"] = 0
                data["target"] = target
                state.save()
                record_ledger(cfg, "jiuzhou", event="directive", cmd=text, target=target)
        state.mark_fired(name)
        state.consume_slot(task)  # at 任务发送成功后占掉这个时点，同一分钟不再重发
        path = snapshot(cfg, win, "after-" + name)
        record(cfg, "sent", task=name, command=text, verified=typed["verified"], confirm=result, shot=path)

        if task.get("log_to") == "liujie":
            record_liujie(cfg, event="sent", task=name, command=text, confirm=result.get("ok"))

        # 应援发成功后记下本次押注（阵营/金额，同日同阵营累加），当晚最后一张榜单据此判输赢
        if task.get("liujie_action") == "support" and result.get("ok"):
            # 2026-11-23 用户：应援确认成功就解除当日争霸熔断。原先 zhengba_halt
            # 只在跨天时自动失效——中午缺一轮应援被熔断后，下午补应援成功也
            # 恢复不了，整天争霸 skipped。万一本轮其实没应援（OCR 假阳性），
            # 下一轮争霸会再收到「未应援」并重新熔断，一轮一次不会刷屏。
            if state.data.pop("zhengba_halt", None) is not None:
                state.save()
                record(cfg, "zhengba_halt_clear", task=name, why="应援成功，当日争霸恢复")
            m = re.match(r"应援(神|佛|道|巫|妖|龙)(?:族|教|界|阵营)?#(\d+)", text)
            if m:
                faction, amount = m.group(1), int(m.group(2))
                day = now.strftime("%Y-%m-%d")
                prev = state.data.get("liujie_bet") or {}
                slot = now.strftime("%H:%M")
                round_id = day + "#" + slot
                current_strategy = locals().get("strategy")
                current_effective = locals().get("effective")
                race_snapshot = locals().get("race_bet")
                peer_changed = bool(locals().get("race_peer_changed"))
                if (current_strategy == "race" and prev.get("round_id") == round_id
                        and prev.get("race")):
                    race_snapshot = race_snapshot or prev.get("race")
                    if current_effective == "append":
                        current_effective = prev.get("effective")
                    peer_changed = peer_changed or bool(prev.get("race_peer_avoid"))
                if (prev.get("date") == day and prev.get("faction") == faction
                        and (current_strategy != "race" or prev.get("round_id") == round_id)):
                    amount += int(prev.get("amount") or 0)
                state.data["liujie_bet"] = {
                    "faction": faction,
                    "amount": amount,
                    "date": day,
                    "slot": slot,
                    "round_id": round_id,
                    "at": time.time(),
                    # 记录外层配置与真正参赛策略，结算按 effective 归因。
                    "strategy": current_strategy,
                    "effective": current_effective,
                    "race": race_snapshot,
                    # 对家改押另记，不能算成参赛策略自己的真实样本。
                    "race_peer_avoid": peer_changed,
                }
                day_bet = state.data.get("liujie_day_bet") or {}
                if day_bet.get("date") != day:
                    day_bet = {"date": day, "total": 0}
                day_bet["total"] = int(day_bet.get("total") or 0) + int(m.group(2))
                state.data["liujie_day_bet"] = day_bet
                state.save()
                record(cfg, "liujie_bet", faction=m.group(1), amount=int(m.group(2)))
                # 2026-11-23：VM 端把这一笔写进共享目录，Mac 端据此避开（user 规则：
                # 虚拟机押妖族，Mac 就押预测推荐的另一组）。写不进只记台账，不影响发送。
                publish_peer_bet(cfg, faction, int(m.group(2)), now,
                                 slot=now.strftime("%H:%M"))

        reply = None
        if task.get("record_reply"):
            wait = float(task.get("reply_wait_sec", 8))
            # 2026-12-08：群刷屏会把「财富」这类面板回执顶掉，单次读不到就丢一整小时
            # 的快照（金币收支小时表出现空档）。配置 reply_retry 后，解析不出关键
            # 字段时重发再读；未配置时保持原来的单次行为。
            retries = max(0, int(task.get("reply_retry") or 0))
            gap = float(task.get("reply_retry_gap_sec", 20))
            parser = REPLY_PARSERS.get(task.get("parse_reply") or "")
            for attempt in range(retries + 1):
                if attempt:
                    time.sleep(gap)
                    try:
                        typed = act.type_into_composer(cfg, win, scale, text)
                        result = act.confirm_sent(cfg, win, scale, text,
                                                  pasted=bool((typed or {}).get("verified")))
                        record(cfg, "sent", task=name, command=text,
                               verified=typed["verified"], confirm=result, retry=attempt)
                    except act.ActError as exc:
                        record(cfg, "act_failed", task=name, reason=str(exc), retry=attempt)
                        break
                time.sleep(wait)
                blob = " ".join(
                    ocr.normalize(l.text)
                    for l in ocr.recognize(capture.crop_ratio(capture.capture(win), cfg.region("messages")))
                )
                shot = snapshot(cfg, win, "reply-" + name)
                reply = {"blob": blob, "winner_hint": parse_winner_hint(blob), "shot": shot,
                         "attempt": attempt}
                if parser:
                    reply["parsed"] = parser(blob)
                record(cfg, "reply", task=name, **reply)
                # 邪族这类世界 boss：回复说「已结束」就今天停机，别继续发到窗口末尾
                halted = apply_reply_halt(cfg, state, task, blob, now)
                if halted:
                    reply["halted"] = halted
                if task.get("log_to") == "liujie":
                    # 每场榜单都存档：写 liujie_last、判输赢、三档阶梯、记台账。
                    # 和「被动收集别人发的榜单」共用 archive_liujie_board，口径一致。
                    arch = archive_liujie_board(cfg, state, task, blob, shot, now,
                                                winner_hint=reply["winner_hint"], command=text,
                                                source="reply")
                    reply["archived"] = arch
                elif task.get("log_to"):
                    record_ledger(cfg, task["log_to"], event="reply", task=name, command=text,
                                  blob=blob, parsed=reply.get("parsed"), shot=shot)
                parsed_now = reply.get("parsed")
                got_data = bool(parsed_now) and (
                    not isinstance(parsed_now, dict)
                    or any(bool(v) or isinstance(v, (int, float)) for v in parsed_now.values())
                )
                if halted or not parser or got_data:
                    break

    parsed = (reply or {}).get("parsed")
    reply_confirmed = bool(parsed) and (
        not isinstance(parsed, dict)
        or any(bool(v) or isinstance(v, (int, float)) for v in parsed.values())
    )
    return {
        "task": name,
        # 输入框 OCR 可能漏读，但有效业务面板已解析成功就证明指令已执行。
        "status": "sent" if result.get("ok") or reply_confirmed else "sent-unconfirmed",
        "command": text,
        "verified": typed["verified"],
        "confirm": result,
        "reply": reply,
        "shot": path,
    }


def _worldboss_bg(cfg, state, task, execute, reason, stop_event):
    """世界boss 后台线程：run_loop 派发后不等待，跑完自己摘掉 in-flight 标记。"""
    # 把 stop_event / cfg 传进新线程的上下文，让世界boss 查询等待里既能响应
    # 本进程 Event，也能响应其它实例写入的磁盘停止广播
    token = _stop_ctx.set(stop_event) if stop_event is not None else None
    cfg_token = _stop_cfg_ctx.set(cfg)
    # 赶路插的一轮：标记 travel，让 _run_worldboss_inner 跳过状态探测直接发技能。
    travel_token = _worldboss_travel_ctx.set("赶路" in (reason or ""))
    try:
        # 2026-11-23：点停止前已经派发出去的那一轮，旧版照样把技能打完
        # （台账 22:48:26 就是在 22:48:21 停止之后发的指令），停止按钮看起来没用。
        if _stopped():
            record(cfg, "stopped", task=task["name"])
            return
        out = execute_task(cfg, state, task, execute, reason)
        _safe_print(json.dumps(out, ensure_ascii=False))
        record(cfg, "task_fire", task=task["name"],
               status=out.get("status"), why=out.get("why"))
        state.fingerprint = None
    except Exception:
        traceback.print_exc()
    finally:
        with _bg_lock:
            _bg_inflight.discard(task["name"])
        if token is not None:
            _stop_ctx.reset(token)
        _stop_cfg_ctx.reset(cfg_token)
        _worldboss_travel_ctx.reset(travel_token)


def _record_log_upload(cfg, out):
    record(cfg, "log_upload", status=out.get("status"), why=out.get("why"),
           instance=out.get("instance"), files=out.get("files"),
           committed=out.get("committed"))


def run_loop(cfg, state, execute, once=False, tick_sec=20, stop_event=None, stop_epoch=None,
             on_tick=None):
    token = _stop_ctx.set(stop_event) if stop_event is not None else None
    cfg_token = _stop_cfg_ctx.set(cfg)
    # 本轮启动时记下 epoch：停止广播比它新才拦，保证「停止→启动」能立刻恢复
    cfg._stop_epoch = int(stop_epoch if stop_epoch is not None else current_stop_epoch(cfg))
    try:
        while not (stop_event is not None and stop_event.is_set()):
            try:
                # 控制台的跨天恢复等轻量回调放在截图前，窗口异常也不能阻断日期复位。
                if on_tick is not None:
                    try:
                        on_tick()
                    except Exception as exc:
                        record(cfg, "tick_callback_error",
                               why="%s: %s" % (type(exc).__name__, exc))
                # 日志定时上传（2026-12-05）：放在截图之前，让截图异常前产生的日志
                # 也有机会被上传；独立后台线程执行，不阻塞本 tick 的任务派发。
                logsync.maybe_upload(
                    cfg, counter_instance(cfg),
                    on_result=lambda out: _record_log_upload(cfg, out))
                # 网页控制台的开关写在磁盘上（另一个 State 实例），每轮先合并，
                # 让页面上的启用/停用、时间改动在下一个 tick 就生效
                state.refresh_task_cfg()
                if _logged_out_waiting():
                    # 微信已退出登录：不截图/不派发任何任务，等到下个探测点再看是否恢复
                    gate_left = max(0.5, min(float(tick_sec),
                                             float(_LOGGED_OUT["until"]) - time.time()))
                    if stop_event is not None:
                        stop_event.wait(gate_left)
                    else:
                        time.sleep(gate_left)
                    continue
                win = capture.find_window(cfg)
                img = capture.capture(win)
                # 乱斗/擂台散场或窗口结束后切回默认群（用户 2026-12-09 / 2026-12-13）；
                # 失败不阻塞主循环。擂台也锁百级群，未入选 halt 后同样要切回。
                try:
                    _luandou_restore_chat_if_done(cfg, win, state)
                    _letai_restore_chat_if_done(cfg, win, state)
                except Exception:
                    pass
                if state.data.pop("sched_error", None) is not None:
                    state.save()
                fp = safety.fingerprint(ocr.recognize(capture.crop_ratio(img, cfg.region("messages"))))
                if safety.layout_changed(state.fingerprint, fp):
                    record(cfg, "layout_changed", prev=state.fingerprint, cur=fp, shot=snapshot(cfg, win, "layout"))
                    state.fingerprint = fp
                # 秘境赶路请求：每个 tick 只消费一次，让这一轮的世界boss
                # 绕过 interval 门禁；仍照常走下面的 _bg_inflight 去重与
                # enabled / 静默 / 每日上限检查，不会并发两轮也不会绕过安全。
                boss_from_travel = _take_worldboss_request()
                if boss_from_travel:
                    record(cfg, "worldboss_travel_kick", why="秘境赶路请求插一轮")
                # 窗口任务到点立即发（用户 2026-12-06）：算出最近一个「启用且
                # 本窗口尚未首 fire」的窗口任务——窗口已开就提到遍历最前先执行，
                # 开窗前 grace 秒内不让别的任务跨窗挤占（dungeon_close 曾把
                # 09:00 整点拖到 09:02 才发争霸）。
                now_ts = time.time()
                pending_win = _pending_window_task(cfg, state, now_ts)
                pending_name = pending_win[2]["name"] if pending_win else None
                win_open_now = bool(pending_win and pending_win[0] <= now_ts < pending_win[1])
                limits = getattr(cfg, "limits", None) or {}
                grace = int(limits.get("window_priority_grace_sec", 60) or 60)
                win_imminent = bool(pending_win and pending_win[0] > now_ts
                                    and pending_win[0] - now_ts <= grace)
                tick_tasks = effective_tasks(cfg, state)
                if win_open_now:
                    tick_tasks = ([t for t in tick_tasks if t["name"] == pending_name]
                                  + [t for t in tick_tasks if t["name"] != pending_name])
                # 空闲任务（task.idle_only，如排位挑战「其他任务都空闲时才做」）：
                # 本 tick 先照常派发普通任务，只有一条普通任务都没执行、也没有后台
                # 任务（世界boss/摘星/轮回）在跑时，才轮到空闲任务。
                idle_tasks = []
                busy_tick = False
                for task in tick_tasks:
                    if _stopped():
                        break
                    if task.get("enabled") is False:
                        continue
                    # 窗口即将开启：其他任务让路，等开窗那一轮先把窗口任务发了
                    if win_imminent and task["name"] != pending_name:
                        continue
                    due, reason = state.due(task, cfg)
                    force_boss = (boss_from_travel and task.get("routine") == "worldboss")
                    if not due and not force_boss:
                        continue
                    if not due and force_boss:
                        reason = "秘境赶路请求插一轮（绕过 interval 门禁）"
                    if task.get("idle_only"):
                        idle_tasks.append((task, reason))
                        continue
                    # 世界boss 一轮（查询+回血+技能面板+4 个技能）要几分钟，
                    # 在独立线程里跑，主循环不被它堵住，其他任务照常按时执行。
                    # 发送层面由 act.SEND_LOCK 按「发指令+读回复」事务串行
                    # 摘星楼爬塔一轮（进场+多层技能连发）同样要几分钟，跟世界boss
                    # 一样放到独立线程，主循环照常派发其他任务（用户 2026-11-26）。
                    bg_job = task.get("routine") in ("worldboss", "zhaixing_tower", "lunhui_boss")
                    if bg_job and not once:
                        key = task["name"]
                        with _bg_lock:
                            if key in _bg_inflight:
                                continue
                            _bg_inflight.add(key)
                        threading.Thread(
                            target=_worldboss_bg,
                            args=(cfg, state, task, execute, reason, stop_event),
                            daemon=True,
                            name="%s-bg" % task.get("routine"),
                        ).start()
                        busy_tick = True
                        continue
                    # 单个任务自己抛异常不能带走整晚调度（2026-11-21 18:00 六界应援
                    # 曾让 run_loop 直接退出）。记台账跳过，下一 tick 再试；
                    # 截图/窗口级的致命错误仍由外层 except 终止并亮到状态区。
                    busy_tick = True
                    try:
                        out = execute_task(cfg, state, task, execute, reason)
                    except Exception as exc:
                        traceback.print_exc()
                        # 异常可能发生在 click 的 down/up 之间或 cmd 按住期间，
                        # 不复位会把系统鼠标/Command 键留在按下态（用户会感觉鼠标卡死）
                        act.release_all()
                        record(cfg, "task_error", task=task["name"],
                               why="%s: %s" % (type(exc).__name__, exc))
                        state.fingerprint = None
                        continue
                    _safe_print(json.dumps(out, ensure_ascii=False))
                    record(cfg, "task_fire", task=task["name"],
                           status=out.get("status"), why=out.get("why"))
                    if out.get("status") == "halted":
                        # 2026-12-13：halted 只表示「该任务今日停止」，任务自身已写
                        # halt_day / task_halt 当日防重（万灵/争霸/乱斗/擂台均如此）。
                        # 绝不能 return 退出整个 run_loop —— 否则乱斗 19:06 散场会把
                        # 当晚 19:40 擂台报名、20:00 擂台进攻、世界boss、双修等全部带走
                        # （本次事故根因）。西行早用 skipped 绕过此坑（见 6064 注释）。
                        record(cfg, "task_day_halt", task=task["name"], why=out.get("why"))
                    state.fingerprint = None
                # 普通任务都跑完了，才轮到空闲任务；本 tick 有任何普通任务执行、
                # 后台任务在跑、或秘境线程还在发指令，就不做
                # （用户 2026-12-16：其他任务空闲时才做这个）。
                for task, reason in idle_tasks:
                    if _stopped() or busy_tick or _bg_inflight or _mission_recent_busy(cfg):
                        break
                    try:
                        out = execute_task(cfg, state, task, execute, reason)
                    except Exception as exc:
                        traceback.print_exc()
                        act.release_all()
                        record(cfg, "task_error", task=task["name"],
                               why="%s: %s" % (type(exc).__name__, exc))
                        state.fingerprint = None
                        continue
                    _safe_print(json.dumps(out, ensure_ascii=False))
                    record(cfg, "task_fire", task=task["name"],
                           status=out.get("status"), why=out.get("why"))
                    if out.get("status") == "halted":
                        record(cfg, "task_day_halt", task=task["name"], why=out.get("why"))
                    state.fingerprint = None
            except capture.WindowNotFound as exc:
                _safe_print(json.dumps({"status": "waiting-window", "why": str(exc)}, ensure_ascii=False))
                record(cfg, "waiting-window", why=str(exc))
            except capture.CaptureError as exc:
                # 截图失败常是窗口切换/录屏瞬时失败；保留错误提示并等下一 tick 恢复，
                # 不能像普通程序缺陷一样退出整条调度线程。
                traceback.print_exc()
                act.release_all()
                record(cfg, "sched_capture_error",
                       why="%s: %s" % (type(exc).__name__, exc))
                state.data["sched_error"] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "why": str(exc),
                }
                state.save()
            except Exception as exc:
                # 不再让「启动按钮点了没反应」——线程退出前把报错亮出来
                traceback.print_exc()
                act.release_all()
                record(cfg, "sched_crash", why="%s: %s" % (type(exc).__name__, exc))
                state.data["sched_error"] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "why": str(exc),
                }
                state.save()
                return
            if once:
                return
            # 睡醒不晚于下一个窗口开启后 1 秒：in_window 按分钟判，过了整点才
            # 命中；提前醒也是空转，故 +1 秒。没有待发窗口就按 tick_sec 节奏。
            sleep_for = float(tick_sec)
            pending_sleep = _pending_window_task(cfg, state, time.time())
            if pending_sleep:
                wake_at = pending_sleep[0] + 1.0
                now_sleep = time.time()
                # 2026-12-19 日志复盘：窗口任务窗口已开但一直没 fire（微信窗口丢失
                # 时 WaitingWindow 提前结束本 tick），wake_at 已在过去 → sleep_for
                # 变成 0 秒，调度空转 170 次/秒刷了 8000+ 条 waiting-window。
                # 只有开窗时刻确实在未来才缩短睡眠，已开窗的交给正常 tick 节奏。
                if wake_at > now_sleep:
                    sleep_for = min(sleep_for, wake_at - now_sleep)
                sleep_for = max(sleep_for, 0.5)
            if stop_event is not None:
                # 可中断的等待：本进程 Event 或任意实例的磁盘广播，1 秒内退出
                deadline = time.time() + sleep_for
                while time.time() < deadline:
                    if stop_event.wait(1.0) or _stopped():
                        return
            else:
                time.sleep(sleep_for)
    finally:
        if token is not None:
            _stop_ctx.reset(token)
        _stop_cfg_ctx.reset(cfg_token)
