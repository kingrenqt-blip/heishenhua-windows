"""台账统计：争霸收支、阵灵掉落、秘境收益（纯读 jsonl，不改任何状态）。

数据来源（都在 cfg.state_dir 下）：
  liujie.jsonl    争霸：liujie_bet 每笔应援、result 每场判定、round 每场榜单
  zhenling.jsonl  镇魂/扫荡掉的阵灵（mission 写，2026-11-24 新增）
  gain.jsonl      「今日秘境收益」每次查询（mission 写；同一天以最后一条为准）

口径（2026-11-24 用户要求「统计应援了多少金币、赢了多少金币」）：
  · 应援花费 = liujie_bet 事件金额累加（每笔实际发出成功才记，含同场追加）。
  · 赢的返还 = 押中第 1 名的场次金额 × 倍率。游戏指令说明原文：
    「仅第 1 名阵营返还个人应援金币 ×5，其余名次无奖励」，倍率默认 5，
    可用 liujie.reward_multiplier 覆盖。
  · 净收益 = 返还 - 花费（负数就是当天亏的）。
  · result 事件在 21 点后每张榜单都会写一次，同一天同阵营同金额只算一场，
    否则一天多张榜单会把同一笔应援重复计入赢。
"""

import glob
import json
import os
import time

DEFAULT_REFUND_X = 5.0        # 「应援X#金额」指令说明：仅第 1 名返还个人应援金币 ×5
# 灵植商店每颗种子的实价（2026-12-15 游戏回执）；也用于补算旧台账里的空金额。
GOLDSHOP_UNIT_GOLD = {
    "聚灵草": 500000,
    "血灵花": 1000000,
    "玄阳果": 1500000,
    "九转莲": 2000000,
}


def _iter_rows(path):
    """逐行读 jsonl，坏行/不存在都跳过（统计绝不能因为一行脏数据炸掉）。"""
    if not os.path.exists(path):
        return
    try:
        fh = open(path, "r", encoding="utf-8")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                yield row


def _day_of(row):
    """台账行属于哪一天：ts 前 10 位（YYYY-MM-DD）。"""
    return str(row.get("ts") or "")[:10]


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def goldshop_amount(item, qty=1, gold=None):
    """购买总金币；已有金额优先，旧种子台账的空金额按固定单价补算。"""
    if gold is not None:
        return _int(gold)
    unit = GOLDSHOP_UNIT_GOLD.get(item)
    return unit * (_int(qty) or 1) if unit is not None else None


# ---------------------------------------------------------------- 争霸收支

def liujie_stats(state_dir, day=None, multiplier=DEFAULT_REFUND_X):
    """争霸应援花费 / 赢的返还 / 净收益。

    multiplier 为返还倍率（默认 5）。返回 dict，字段名直接给控制台用：
      bet_today/bet_total       应援花费
      win_today/win_total       押中第 1 名的返还（游戏到账金币）
      net_today/net_total       净收益 = 返还 - 花费
      rounds_won/lost[_total]   判定过的胜/败场次
      last                      最近一场判定（含阵营、金额、赢输、返还）
    """
    today = day or time.strftime("%Y-%m-%d")
    mult = float(multiplier or DEFAULT_REFUND_X)

    bets = []        # 每笔应援：{day, faction, amount}
    results = []     # 每场判定：{day, faction, amount, win}
    seen = set()     # 去重：同一天同阵营同金额的判定只算一场
    bet_seen = set()  # 应援去重：两个台账都写了同一笔时只算一次

    def _add_bet(row):
        amount = _int(row.get("amount"))
        if amount <= 0:
            return
        d = _day_of(row)
        faction = row.get("faction")
        # (日期/阵营/金额/秒级时间) 去重：历史在 logs，新代码可能在专项台账，
        # 两边都写同一笔时用同一把 key，不会把 1000 万算成 2000 万。
        key = (d, faction, amount, str(row.get("ts") or "")[:19])
        if key in bet_seen:
            return
        bet_seen.add(key)
        bets.append({"day": d, "faction": faction, "amount": amount,
                     "ts": row.get("ts")})

    # 真实应援花费写在通用台账 logs/YYYYMMDD.jsonl（scheduler.record(cfg, "liujie_bet")），
    # 专项台账 liujie.jsonl 只有 sent/result/round。两个来源都读，兼容历史与新版。
    for path in sorted(glob.glob(os.path.join(state_dir, "logs", "*.jsonl"))):
        for row in _iter_rows(path):
            if row.get("event") == "liujie_bet":
                _add_bet(row)

    for row in _iter_rows(os.path.join(state_dir, "liujie.jsonl")):
        ev = row.get("event")
        d = _day_of(row)
        if ev == "liujie_bet":
            _add_bet(row)
        elif ev == "result":
            bet = row.get("bet") or {}
            faction = bet.get("faction") or row.get("faction")
            amount = _int(bet.get("amount") if bet.get("amount") is not None
                          else row.get("amount"))
            key = (d, faction, amount)
            if key in seen:
                continue
            seen.add(key)
            win = row.get("result") == "win"
            # 新版台账直接记了 refund（含实际倍率）；旧行按默认倍率回算
            refund = _int(row.get("refund")) if row.get("refund") is not None else None
            results.append({"day": d, "faction": faction, "amount": amount,
                            "win": win, "refund": refund,
                            "winner": row.get("winner"),
                            "ts": row.get("ts")})

    def _sum(rows, field, only_today):
        return sum(r[field] for r in rows if not only_today or r["day"] == today)

    bet_today = _sum(bets, "amount", True)
    bet_total = _sum(bets, "amount", False)

    def _win(only_today):
        total = 0
        for r in results:
            if not r["win"] or (only_today and r["day"] != today):
                continue
            total += r["refund"] if r["refund"] is not None else int(r["amount"] * mult)
        return int(total)

    win_today, win_total = _win(True), _win(False)
    won = sum(1 for r in results if r["win"])
    lost = sum(1 for r in results if not r["win"])
    won_today = sum(1 for r in results if r["win"] and r["day"] == today)
    lost_today = sum(1 for r in results if not r["win"] and r["day"] == today)

    last = results[-1] if results else None
    if last:
        refund = last["refund"] if last["refund"] is not None else (
            int(last["amount"] * mult) if last["win"] else 0)
        last = dict(last, refund=refund)

    return {
        "day": today,
        "multiplier": mult,
        "bet_today": int(bet_today), "bet_total": int(bet_total),
        "win_today": int(win_today), "win_total": int(win_total),
        "net_today": int(win_today - bet_today), "net_total": int(win_total - bet_total),
        "rounds_won": won_today, "rounds_lost": lost_today,
        "rounds_won_total": won, "rounds_lost_total": lost,
        "bets_today": sum(1 for b in bets if b["day"] == today),
        "last": last,
    }


# ---------------------------------------------------------------- 阵灵掉落

def zhenling_stats(state_dir, day=None, limit=20):
    """镇魂/扫荡掉的阵灵统计：今日与累计数量、按种类拆分、附带金币。

    zhenling.jsonl 一行一次掉落：
      {"ts","event":"drop","boss":"乾天界主","kind":"天罡阵灵","n":1,"gold":234469,"from":"挑战镇魂#3"}
    """
    today = day or time.strftime("%Y-%m-%d")
    drops = []
    for row in _iter_rows(os.path.join(state_dir, "zhenling.jsonl")):
        if row.get("event", "drop") != "drop":
            continue
        drops.append({
            "day": _day_of(row), "ts": row.get("ts"),
            "boss": row.get("boss"), "kind": row.get("kind") or "阵灵",
            "n": max(1, _int(row.get("n")) or 1), "gold": _int(row.get("gold")),
            "from": row.get("from"),
        })

    def agg(rows):
        kinds, order = {}, []
        for r in rows:
            k = r["kind"]
            if k not in kinds:
                kinds[k] = 0
                order.append(k)
            kinds[k] += r["n"]
        return [{"kind": k, "n": kinds[k]} for k in sorted(order, key=lambda x: -kinds[x])]

    todays = [r for r in drops if r["day"] == today]
    return {
        "day": today,
        "count_today": sum(r["n"] for r in todays),
        "count_total": sum(r["n"] for r in drops),
        "kinds_today": agg(todays),
        "kinds_total": agg(drops),
        "gold_today": sum(r["gold"] for r in todays),
        "gold_total": sum(r["gold"] for r in drops),
        "drops_today": list(reversed(todays))[:limit],
    }


def zhenling_progress(state_dir):
    """最近一次「装备」记录的槽位阵灵觉醒进度（阵灵进度记录任务写入）。

    zhenling.jsonl 里 event="progress"：
      {"ts","event":"progress","pieces":[{"slot":1,"stat":"攻击",
       "spirit":"天罡阵灵","progress":53}, ...]}
    同一天可能记多次，取最后一条（最新）；读不到返回 has_data=False，
    页面据此提示启用任务，不要显示一片空白当成「进度为 0」。
    """
    latest = None
    for row in _iter_rows(os.path.join(state_dir, "zhenling.jsonl")):
        if row.get("event") != "progress":
            continue
        pieces = row.get("pieces")
        if not isinstance(pieces, list):
            continue
        clean = []
        for p in pieces:
            if not isinstance(p, dict):
                continue
            slot = _int(p.get("slot"))
            if slot <= 0:
                continue
            prog = p.get("progress")
            clean.append({
                "slot": slot,
                "stat": p.get("stat"),
                "spirit": p.get("spirit"),
                "progress": prog if isinstance(prog, (int, float)) else None,
            })
        if clean:
            latest = {"day": _day_of(row), "ts": row.get("ts"),
                      "pieces": sorted(clean, key=lambda x: x["slot"])}
    if latest is None:
        return {"has_data": False, "day": None, "ts": None, "pieces": []}
    latest["has_data"] = True
    return latest


# ---------------------------------------------------------------- 秘境收益

def gain_stats(state_dir, day=None, days=7, state_gain=None):
    """「今日秘境收益」查询结果 → 今日金币/材料 + 最近若干天。

    gain.jsonl 一行一次查询（当日累计值，不是增量），所以同一天以最后一条为准。
      {"ts","event":"gain","day":"2026-11-24","gold":11148126,"exp":null,
       "items":[["破阵石",35],...],"tag":"离开神界"}
    state_gain：state.json 里 mission 的当日收益快照。新版 mission 查收益时会写
    gain.jsonl，但升级前只有 state.json 有数据；传入它作为「当天还没落盘」的兜底，
    避免控制台上线第一天显示「今天还没查到」。
    """
    today = day or time.strftime("%Y-%m-%d")
    by_day = {}
    for row in _iter_rows(os.path.join(state_dir, "gain.jsonl")):
        d = row.get("day") or _day_of(row)
        if not d:
            continue
        items = []
        for it in row.get("items") or []:
            if isinstance(it, (list, tuple)) and len(it) >= 2:
                items.append([str(it[0]), _int(it[1])])
        by_day[d] = {
            "day": d, "ts": row.get("ts"),
            "gold": _int(row.get("gold")) if row.get("gold") is not None else None,
            "exp": _int(row.get("exp")) if row.get("exp") is not None else None,
            "items": items, "tag": row.get("tag"),
        }
    # state.json 兜底：同一天、gain.jsonl 里没有才用；日期不符（跨天）不认。
    if state_gain and str(state_gain.get("day") or "")[:10] == today and today not in by_day:
        items = []
        for it in state_gain.get("items") or []:
            if isinstance(it, (list, tuple)) and len(it) >= 2:
                items.append([str(it[0]), _int(it[1])])
        by_day[today] = {
            "day": today, "ts": state_gain.get("at"),
            "gold": _int(state_gain.get("gold")) if state_gain.get("gold") is not None else None,
            "exp": _int(state_gain.get("exp")) if state_gain.get("exp") is not None else None,
            "items": items, "tag": state_gain.get("tag"),
        }
    ordered = [by_day[d] for d in sorted(by_day)][-max(1, int(days)):]
    today_row = by_day.get(today)
    return {
        "day": today,
        "today": today_row,
        "gold_today": (today_row or {}).get("gold") or 0,
        "items_today": (today_row or {}).get("items") or [],
        "days": ordered,
        "gold_recent": sum((r.get("gold") or 0) for r in ordered),
        "has_today": bool(today_row),
    }


def gain_summary_line(gain):
    """一行文字摘要：金币 + 材料种数（控制台卡片用）。"""
    if not gain or not gain.get("has_today"):
        return "今天还没查到（进秘境后自动查，或点「查今日收益」）"
    row = gain["today"] or {}
    gold = row.get("gold")
    items = row.get("items") or []
    parts = []
    if gold is not None:
        parts.append("金币 %s" % format(int(gold), ","))
    if items:
        parts.append("%d 种材料" % len(items))
    return "·".join(parts) or "回复里没读到数字"


# ---------------------------------------------------------------- 财富快照：每小时赚/花

def wealth_hourly_stats(state_dir, hours=24):
    """读 wealth.jsonl 财富快照，按相邻快照差值聚合每小时金币赚/花。

    口径：wealth_snapshot 任务约每小时发一次「财富」，parsed.金币 是当时余额快照。
    相邻两条快照的差值 = 这段时间的净变化：正增量记「赚」，负增量记「花」，
    差值归属到「后一条快照所在的小时」（变化在该小时内被观测到）。
    余额下降不一定全是消费（也可能是应援押注等），这里按余额变化如实反映。

    返回：当前余额、今日 0~23 点每小时赚/花/净、近 24h 合计与速率、
    按近 24h 毛收入速率估算攒到 1 亿的耗时。
    """
    from datetime import datetime, timedelta
    snaps = []
    for row in _iter_rows(os.path.join(state_dir, "wealth.jsonl")):
        p = row.get("parsed") or {}
        g = p.get("金币")
        if g is None:
            continue
        try:
            ts = datetime.fromisoformat(str(row.get("ts") or "").replace("Z", ""))
        except Exception:
            continue
        snaps.append((ts, _int(g)))
    snaps.sort(key=lambda x: x[0])

    today_str = time.strftime("%Y-%m-%d")
    today_hours = [{"hour": h, "earned": 0, "spent": 0, "net": 0, "snapshots": 0}
                   for h in range(24)]

    # 差值归属桶：(date_str, hour) -> earned/spent
    buckets = {}
    for i in range(1, len(snaps)):
        prev_ts, prev_g = snaps[i - 1]
        cur_ts, cur_g = snaps[i]
        diff = cur_g - prev_g
        key = (cur_ts.strftime("%Y-%m-%d"), cur_ts.hour)
        b = buckets.setdefault(key, {"earned": 0, "spent": 0, "net": 0, "snapshots": 0})
        if diff > 0:
            b["earned"] += diff
        elif diff < 0:
            b["spent"] += -diff
        b["net"] += diff
        b["snapshots"] += 1

    for h in range(24):
        b = buckets.get((today_str, h))
        if b:
            today_hours[h] = dict(b, hour=h)
    today_earned = sum(x["earned"] for x in today_hours)
    today_spent = sum(x["spent"] for x in today_hours)

    # 近 24h：最后一条快照往前推 24 小时内的所有差值
    last24 = {"earned": 0, "spent": 0, "net": 0}
    covered_hours = set()
    if snaps:
        cutoff = snaps[-1][0] - timedelta(hours=24)
        for i in range(1, len(snaps)):
            prev_ts, prev_g = snaps[i - 1]
            cur_ts, cur_g = snaps[i]
            if cur_ts <= cutoff:
                continue
            diff = cur_g - prev_g
            if diff > 0:
                last24["earned"] += diff
            elif diff < 0:
                last24["spent"] += -diff
            last24["net"] += diff
            covered_hours.add(cur_ts.strftime("%Y-%m-%d %H"))
    covered_n = max(1, len(covered_hours))
    earn_rate = last24["earned"] // covered_n      # 毛收入/小时（按有变化的小时摊）
    net_rate = last24["net"] // 24                 # 净变化/小时（按 24h 摊）

    current = snaps[-1][1] if snaps else 0
    current_ts = snaps[-1][0].strftime("%Y-%m-%d %H:%M:%S") if snaps else None

    target = 100_000_000
    remain = max(0, target - current)
    eta_gross = remain / earn_rate if earn_rate > 0 else None
    eta_net = remain / net_rate if net_rate > 0 else None

    # 最近 N 个有数据的小时（倒序取再翻正，给面板画趋势用）
    recent = []
    for key in sorted(buckets, reverse=True):
        b = buckets[key]
        recent.append({
            "label": key[0][5:] + " " + str(key[1]).zfill(2),
            "earned": b["earned"], "spent": b["spent"], "net": b["net"],
            "snapshots": b["snapshots"],
        })
        if len(recent) >= hours:
            break
    recent.reverse()

    return {
        "has_data": bool(snaps),
        "current": current,
        "current_ts": current_ts,
        "today": {
            "date": today_str,
            "earned": today_earned,
            "spent": today_spent,
            "net": today_earned - today_spent,
            "hours": today_hours,
        },
        "last24h": dict(last24, covered_hours=len(covered_hours),
                        earn_rate=earn_rate, net_rate=net_rate),
        "eta": {"target": target, "remain": remain,
                "gross_hours": eta_gross, "net_hours": eta_net},
        "recent": recent,
    }


# ---------------------------------------------------------------- 金币商店购买

def goldshop_stats(state_dir, day=None, limit=30):
    """金币商店购买台账：每次「金币购买#N / 购买灵植#…」成功记一笔。

    goldshop.jsonl 一行一次购买：
      {"ts","event":"buy","item":"秘境通行令","qty":1,"gold":10000000,"cmd":"金币购买#33"}
    种子的空金额按固定单价补算；其他物品确实读不到金额时才不计入合计。
    """
    today = day or time.strftime("%Y-%m-%d")
    rows = []
    for row in _iter_rows(os.path.join(state_dir, "goldshop.jsonl")):
        if row.get("event") != "buy":
            continue
        item = row.get("item") or "物品"
        qty = _int(row.get("qty")) or 1
        rows.append({
            "day": _day_of(row), "ts": row.get("ts"),
            "item": item,
            "qty": qty,
            "gold": goldshop_amount(item, qty, row.get("gold")),
            "cmd": row.get("cmd"),
        })

    def _sum(rs):
        return sum(r["gold"] for r in rs if r["gold"] is not None)

    todays = [r for r in rows if r["day"] == today]
    return {
        "day": today,
        "has_data": bool(rows),
        "count_today": len(todays),
        "count_total": len(rows),
        "gold_today": _sum(todays),
        "gold_total": _sum(rows),
        "purchases": list(reversed(rows))[:limit],
    }
