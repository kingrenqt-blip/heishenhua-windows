"""本地网页控制台：总览/日志/秘境任务 + 每个任务一个 tab，自己开任务、设启动时间。

秘境任务随定时循环自动启动（mission.follow_scheduler），无需单独点「启动秘境任务」；
停止仍走秘境页的应急按钮，避免异步停止覆盖「停止→立刻启动」。
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import safety, scheduler, stats
from .config import Config
from .mission import Mission

# 2026-12-13 用户：重启服务后浏览器里还是旧页面（旧 HTML/JS），必须手动刷新才能看到
# 新功能/新提示。把本次进程的 boot_id 放进 /api/status，前端轮询发现变了就自动刷新。
BOOT_ID = "%d-%d" % (int(time.time() * 1000), os.getpid())


def _fmt_ts(ts):
    dt = datetime.fromtimestamp(ts)
    if dt.strftime("%Y-%m-%d") == datetime.now().strftime("%Y-%m-%d"):
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%m-%d %H:%M")


def _fmt_interval(sec):
    if sec % 3600 == 0:
        return "每%d小时" % (sec // 3600)
    if sec % 60 == 0:
        return "每%d分钟" % (sec // 60)
    return "每%ds" % sec


def _plan_text(task):
    bits = []
    interval = int(task.get("interval_sec") or 0)
    if interval:
        bits.append(_fmt_interval(interval))
    at_list = task.get("at") or []
    if at_list:
        # 有 weekdays 时下面会单独写「周X」，前面再挂「每天」会自相矛盾
        if task.get("at_override"):
            mark = "覆盖"
        elif task.get("weekdays") is None:
            mark = "每天"
        else:
            mark = ""
        bits.append(("%s %s" % (mark, " ".join(at_list))).strip())
    weekdays = task.get("weekdays")
    if weekdays is not None:
        names = {0: "一", 1: "二", 2: "三", 3: "四", 4: "五", 5: "六", 6: "日"}
        bits.append("周" + "/".join(names.get(int(x), str(x)) for x in weekdays))
    if task.get("window"):
        bits.append("仅" + " ".join(task["window"]))
    # 任务级目标群（2026-11-28）：乱斗报名/开打必须在「百级群」，页面上标出来，
    # 免得看到 19:00 到点却不知道它会先切群。
    group = task.get("group")
    if isinstance(group, dict) and group.get("match"):
        bits.append("群:" + str(group["match"]))
    elif isinstance(group, str) and group.strip():
        bits.append("群:" + group.strip())
    return " · ".join(bits) or "手动"


def _tail_logs(cfg, lines=200):
    """日志看板数据：scheduler.record 写的 .wxmacro/logs/*.jsonl 尾部 N 条，新的在前。"""
    files = sorted(glob.glob(os.path.join(cfg.state_dir, "logs", "*.jsonl")))
    rows = []
    for path in reversed(files):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                chunk = fh.readlines()
        except Exception:
            continue
        rows = chunk + rows
        if len(rows) >= lines:
            break
    out = []
    for line in rows[-lines:]:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    out.reverse()
    return out


def shared_db_status(cfg):
    """本机台账状态（2026-12-13 起只读本地，不再连 PostgreSQL）。

    争霸页原来显示「三台是否在同一份库上」；现在各机只记本机台账，
    这里返回本机的榜单张数与档位，页面据此标注「本地台账」。
    """
    db = getattr(scheduler, "ledgerdb", None)
    if db is None:
        return {"on": False, "why": "台账模块未加载"}
    info = db.stats(cfg) or {}
    tier = info.get("liujie_tier") or {}
    return {"on": True, "local": True,
            "db": info.get("db") or "local:%s" % getattr(cfg, "state_dir", ""),
            "instance": info.get("instance"),
            "boards": info.get("liujie_boards"),
            "tier": tier.get("tier"), "tier_by": tier.get("by")}


def counters_payload(cfg, day=None):
    """各微信号今日次数（本机 ``.wxmacro/task_counter.jsonl`` + 各机上传的当日快照）。

    2026-12-13 用户：不再共享数据，只读本机台账。每台按配置的微信号昵称写行；
    别的机器把自己当天的次数快照随日志上传到 ``.wxmacro/log-upload/<微信号>/``，
    这里一并合并显示（同一 微信号+任务 取更新时间新的一行）。
    """
    db = getattr(scheduler, "ledgerdb", None)
    day = day or datetime.now().strftime("%Y-%m-%d")
    if db is None:
        return {"day": day, "on": False, "why": "台账模块未加载", "rows": []}
    rows = db.counters(cfg, day, with_upload=True) or []
    return {"day": day, "on": True, "local": True,
            "why": "" if rows else "还没有次数台账（本机任务跑一轮或别机上传后会出现）",
            "rows": rows}


def tasknotes_payload(cfg, limit=40):
    """本机最近的「任务结论」心跳（``.wxmacro/task_notes.jsonl`` / ledger='task'）。

    任务每轮收尾都会写一条 status+why，这里汇总给控制台，
    「为什么没做」一眼能看出来。2026-12-13 起只读本机文件。
    """
    db = getattr(scheduler, "ledgerdb", None)
    if db is None:
        return {"on": False, "why": "台账模块未加载", "rows": []}
    rows = db.recent_tasks(cfg, limit=limit) or []
    return {"on": True, "local": True,
            "why": "" if rows else "本机还没有任务心跳",
            "rows": rows}


def liujie_rounds_payload(cfg, limit=100):
    """控制台「争霸榜首」页数据：每场榜单的第 1 名 + 当前排除的阵营。

    历史行没有 first 字段时，scheduler.read_liujie_rounds 已从 blob 补算；
    这里只做展示格式化，不写任何台账。
    """
    rounds = []
    for row in scheduler.read_liujie_rounds(cfg, limit=limit):
        first = row.get("first") or {}
        ranked = row.get("ranked") or []
        rounds.append({
            "ts": row.get("ts") or "",
            # 旧台账里存的是「佛族/道族/巫族」，统一按官方名展示（不改历史文件）
            "first": scheduler.normalize_faction_name(first.get("name")) or "读不出",
            "faction": first.get("faction") or "",
            "has_first": bool(first.get("faction")),
            "score": first.get("score"),
            "recovered": bool(row.get("first_recovered")),
            "ranked": [{"name": scheduler.FACTION_FULL.get(r.get("faction"), r.get("faction")),
                        "score": r.get("score")} for r in ranked],
            "scored": row.get("scored"),
            "bet": row.get("bet") or {},
            "stake_low": bool(row.get("stake_low")),
            "blob": (row.get("blob") or "")[:300],
        })
    state = safety.State(cfg)
    winner = state.data.get("liujie_last_winner") or {}
    exclude = scheduler.liujie_last_winner(state, cfg)
    lj = cfg.liujie or {}
    valid = [r for r in rounds if r["has_first"]]
    prediction = scheduler.predict_next_support(cfg, state)
    return {
        "prediction": prediction,
        "stats": prediction["stats"],
        "bet_default": int(lj.get("bet_default") or 10000000),
        "bet_win_min": int(lj.get("bet_win_min") or 5000000),
        "bet_after_loss": int(lj.get("bet_after_loss") or 1000000),
        "use_prediction": lj.get("use_prediction", True) is not False,
        "rounds": rounds,
        "latest_valid": valid[0] if valid else None,
        "valid_count": len(valid),
        "exclude": {"faction": exclude,
                    "name": scheduler.FACTION_FULL.get(exclude, "—") if exclude else "—"},
        "winner": {"name": scheduler.normalize_faction_name(winner.get("name")),
                   "score": winner.get("score"),
                   "ts": winner.get("ts"), "source": winner.get("source")},
        "skip_last_winner": lj.get("skip_last_winner", True) is not False,
        "skip_winner_on_append": lj.get("skip_winner_on_append", True) is not False,
        # 2026-11-25：多策略按近期胜率自动切换；auto 解析成实际策略展示
        "strategy": prediction.get("strategy") or scheduler.liujie_strategy(cfg, state),
        "strategy_choices": [
            {"value": "race", "label": "实战赛马（3场守擂+1场挑战）"},
            {"value": "adaptive", "label": "轮转自适应（连庄跟随/日内主导）"},
            {"value": "auto", "label": "自动择优（按近期胜率）"},
            {"value": "follow", "label": "跟随上一场榜首"},
            {"value": "avoid", "label": "排除上一场榜首（旧）"},
            {"value": "off", "label": "不看榜首"},
            {"value": "predict", "label": "确定性预测打分"},
        ],
        "strategy_override": bool(state.data.get("liujie_strategy")),
        "strategy_config": scheduler.liujie_strategy(cfg, state, resolve_auto=False),
        "strategy_stats": scheduler.liujie_strategy_stats(cfg, state),
        "race": prediction.get("race"),
        "race_stats": prediction.get("race_stats"),
        "loss_streak": prediction.get("loss_streak") or 0,
        "loss_switch": prediction.get("loss_switch"),
        # 本机台账状态（2026-12-13 起不再有共享库）：榜单张数 + 争霸档位
        "shared_db": shared_db_status(cfg),
        "round_count": len(rounds),
        # 2026-11-23：对家（VM）当日押注台账，页面提示「为什么押这组」
        "avoid_peer": scheduler.peer_enabled(cfg),
        "peer": prediction.get("peer"),
    }


def task_rows(cfg, state):
    """定时循环任务清单：含网页控制台里的启用开关与时间覆盖。"""
    rows = []
    config_at = {t.get("name"): [str(x) for x in (t.get("at") or [])] for t in cfg.tasks}
    for task in scheduler.effective_tasks(cfg, state):
        name = task["name"]
        due, why = state.due(task, cfg)
        row = {
            "name": name,
            "label": task.get("label") or name,
            "command": scheduler.task_command(cfg, task, state),
            "plan": _plan_text(task),
            "today": state.task_sent_today(name),
            "cap": int(task.get("daily_max") or 0) or None,
            "last": _fmt_ts(state.last_fire(name)) if state.last_fire(name) else None,
            "due": bool(due),
            "due_why": why,
            "enabled": task.get("enabled", True),
            "at": task.get("at") or [],
            "at_default": config_at.get(name) or [],
            "at_override": bool(task.get("at_override")),
            "routine": task.get("routine"),
        }
        if task.get("spend"):
            sec = cfg.raw.get("spend") or {}
            st = state.data.get("stats") or {}
            if st.get("at"):
                row["gate"] = "钻石%d/%d(%d分钟前)" % (
                    st.get("diamonds", 0),
                    int(sec.get("min_diamonds", 150000)),
                    int((time.time() - float(st["at"])) / 60),
                )
            else:
                row["gate"] = "钻石未查"
        if task.get("routine") == "level10":
            # 十级奖励（2026-11-28）：页面直接显示台账里的角色等级与下一档，
            # 不用点进任务详情猜它今天为什么没发。state 里的值可能被别的线程
            # 的旧快照覆盖，所以台账优先。
            d = state.data.get("level10") or {}
            led_level, _ = scheduler._ledger_level(cfg)
            led_claimed, _ = scheduler._ledger_claim_state(cfg)
            level = d.get("level") or led_level
            claimed = max(int(d.get("claimed") or 0), led_claimed, 100)
            row["gate"] = "角色 %s 级 · 已领到 %d 级 · 下次 %d 级" % (
                level or "?", claimed, claimed + 10)
        if task.get("routine") == "zhenfa":
            default_slots = [int(x) for x in ((cfg.zhenfa or {}).get("upgrade_slots") or [])]
            slots = task.get("slots")
            if slots is None:
                slots = default_slots
            else:
                slots = [int(x) for x in slots]
            row["slots"] = slots
            row["slots_default"] = default_slots
            row["command"] = "升级阵法#" + "/".join(str(x) for x in slots)
        if task.get("routine") == "zhenling_auto":
            sec = cfg.zhenling or {}
            defaults = {
                "awaken_slots": [int(x) for x in (sec.get("slots") or [])],
                "awaken_count": int(sec.get("count", 10)),
                "awaken_min_stock": int(sec.get("min_stock", 20)),
                "awaken_max_progress": int(sec.get("max_progress", 65)),
            }
            for key, val in defaults.items():
                row[key + "_default"] = val
                row[key] = task.get(key) if task.get(key) is not None else val
            row["command"] = str(sec.get("awaken_cmd") or "一键觉醒阵灵#{slot}#{count}")
        if task.get("routine") == "equip_strengthen":
            sec = cfg.raw.get("equip_strengthen") or {}
            defaults = [int(x) for x in (sec.get("slots") or [])]
            row["strengthen_slots_default"] = defaults
            row["strengthen_slots"] = (task.get("strengthen_slots")
                                       if task.get("strengthen_slots") is not None else defaults)
            row["command"] = "背包#强化石→按优先级平均分配→专属一键强化#序号#次数"
        if task.get("routine") == "equip":
            sec = cfg.equip or {}
            defaults = [int(x) for x in (sec.get("slots") or list(range(1, 15)))]
            slots = task.get("equip_slots")
            slots = sorted(defaults if slots is None else [int(x) for x in slots])
            row["equip_slots"] = slots
            row["equip_slots_default"] = defaults
            tpl = str(sec.get("batch_command") or "").strip()
            if "{slots}" in tpl:
                row["command"] = tpl.replace("{slots}", "".join("#%d" % s for s in slots))
        if task.get("routine") == "garden":
            # 2026-12-15 用户：种什么/买种子/种几块地在卡片上直接可配。
            # 空 = 回退 config.yaml 的 garden 段。
            sec = cfg.raw.get("garden") or {}
            row["seed_buy_default"] = bool(sec.get("seed_buy", True))
            # 0 = 按空地自动买，不能用 `or 6`（会把 0 吞成 6）
            row["seed_qty_default"] = (6 if sec.get("seed_qty") is None
                                       else int(sec.get("seed_qty")))
            row["plant_lands_default"] = int(sec.get("plant_lands") or 0)
            row["plant_default"] = str(sec.get("plant") or "聚灵草")
            row["tier_default"] = int(sec.get("tier") or 1)
            row["seed_buy"] = (row["seed_buy_default"] if task.get("seed_buy") is None
                               else bool(task.get("seed_buy")))
            row["seed_qty"] = (row["seed_qty_default"] if task.get("seed_qty") is None
                               else int(task.get("seed_qty")))
            row["plant_lands"] = (row["plant_lands_default"] if task.get("plant_lands") is None
                                  else int(task.get("plant_lands")))
            row["garden_plant"] = (row["plant_default"] if task.get("plant") is None
                                   else str(task.get("plant")))
            row["garden_tier"] = (row["tier_default"] if task.get("tier") is None
                                  else int(task.get("tier")))
            # 「灵植商店#阶」实价（2026-12-15 真实回执）：一阶单价/成熟时长
            row["garden_plants"] = [
                {"name": "聚灵草", "price": "50万", "hours": 2},
                {"name": "血灵花", "price": "100万", "hours": 3},
                {"name": "玄阳果", "price": "150万", "hours": 4},
                {"name": "九转莲", "price": "200万", "hours": 6},
            ]
            buy = ("按空地自动买" if row["seed_qty"] <= 0
                   else "买%d颗" % row["seed_qty"]) if row["seed_buy"] else "不买"
            plant = ("一键全种" if row["plant_lands"] <= 0
                     else "每轮种%d块" % row["plant_lands"])
            row["command"] = "查探灵植园/收获/一键种植#%s#%d/除虫/缺种子%s" % (
                row["garden_plant"], row["garden_tier"], buy)
            row["plan"] = "%s · %s %d阶 · %s" % (
                row.get("plan") or "", row["garden_plant"], row["garden_tier"], plant)
        rows.append(row)
    return rows


PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>黑神话控制台</title>
<style>
 :root{
   --ink:#3a2b57; --ink-soft:#6b5a8a; --accent:#ff6fa5; --accent2:#8b7cf6;
   --mint:#5ec8b0; --gold:#ffb454; --glass:rgba(255,255,255,.72);
   --line:rgba(139,124,246,.28); --shadow:0 8px 26px rgba(124,90,190,.16);
 }
 *{box-sizing:border-box}
 body{
   color:var(--ink);font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
   margin:0;padding:24px 28px 60px;min-height:100vh;
   background:
     radial-gradient(circle at 12% 8%, rgba(255,190,220,.55), transparent 32%),
     radial-gradient(circle at 88% 4%, rgba(180,170,255,.5), transparent 30%),
     radial-gradient(circle at 50% 100%, rgba(160,235,220,.4), transparent 45%),
     linear-gradient(135deg,#fdf2f8 0%,#f3f0ff 45%,#eef7f6 100%);
   background-attachment:fixed;
 }
 body::before{
   content:"";position:fixed;inset:0;pointer-events:none;opacity:.5;z-index:0;
   background-image:
     radial-gradient(2px 2px at 20% 30%,#ffb3d1 40%,transparent 41%),
     radial-gradient(2px 2px at 70% 18%,#b7a8ff 40%,transparent 41%),
     radial-gradient(1.5px 1.5px at 40% 70%,#8fe0d0 40%,transparent 41%),
     radial-gradient(2px 2px at 85% 60%,#ffd59b 40%,transparent 41%),
     radial-gradient(1.5px 1.5px at 10% 85%,#b7a8ff 40%,transparent 41%);
   background-size:220px 220px,260px 260px,300px 300px,340px 340px,280px 280px;
 }
 body>*{position:relative;z-index:1}
 h1{
   font-size:26px;margin:0 0 20px;letter-spacing:1px;font-weight:800;
   background:linear-gradient(100deg,#ff6fa5,#a06bff 55%,#4bb9c9);
   -webkit-background-clip:text;background-clip:text;color:transparent;
   filter:drop-shadow(0 2px 6px rgba(160,107,255,.25));
 }
 h2{font-size:16px;margin:0 0 12px;color:var(--ink);font-weight:700}
 h2::before{content:"❀ ";color:var(--accent)}

 /* ---- Tab 立绘卡片 ---- */
 .tabs{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:20px;padding:4px 2px 10px;
   border-bottom:2px dashed var(--line)}
 .tab{
   position:relative;display:flex;align-items:center;gap:8px;
   background:var(--glass);color:var(--ink-soft);
   border:2px solid var(--line);border-radius:16px;
   padding:6px 15px 6px 7px;font-size:13px;font-weight:600;cursor:pointer;
   box-shadow:0 3px 10px rgba(124,90,190,.08);
   transition:transform .18s,box-shadow .18s,border-color .18s,background .18s;
   backdrop-filter:blur(6px);
 }
 .tab img{
   width:34px;height:34px;border-radius:11px;object-fit:cover;object-position:top center;
   border:2px solid #fff;box-shadow:0 2px 6px rgba(90,60,150,.25);flex:none;
 }
 .tab:hover{transform:translateY(-3px);border-color:var(--accent);
   box-shadow:0 8px 20px rgba(255,111,165,.3);color:var(--ink)}
 .tab.active{
   color:#fff;border-color:transparent;
   background:linear-gradient(120deg,#ff7fb0,#9b7bf7);
   box-shadow:0 8px 22px rgba(139,124,246,.42);
 }
 .tab.active img{border-color:#fff;box-shadow:0 0 0 2px rgba(255,255,255,.5)}
 .tab.off::after{content:"·停";color:#ff5d7a;font-size:11px}
 .tab.active.off::after{color:#fff}

 /* ---- 数据卡片 ---- */
 .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:18px}
 .card{
   position:relative;background:var(--glass);border:2px solid var(--line);
   border-radius:18px;padding:14px 18px;min-width:150px;
   box-shadow:var(--shadow);backdrop-filter:blur(8px);overflow:hidden;
   transition:transform .18s,box-shadow .18s;
 }
 .card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:5px;
   background:linear-gradient(180deg,var(--accent),var(--accent2))}
 .card:hover{transform:translateY(-3px);box-shadow:0 12px 28px rgba(124,90,190,.22)}
 .card .label{font-size:12px;color:var(--ink-soft);margin-bottom:7px;font-weight:600}
 .card .value{font-size:17px;font-weight:800;color:var(--ink)}
 .ok{color:#159c72} .bad{color:#e04060} .dim{color:#8f83ab}

 /* ---- 按钮 ---- */
 button{
   background:linear-gradient(120deg,#ff85b5,#a17cf8);color:#fff;border:0;
   border-radius:12px;padding:10px 18px;font-size:14px;font-weight:700;cursor:pointer;
   margin:0 10px 10px 0;box-shadow:0 4px 12px rgba(139,124,246,.3);
   transition:transform .15s,box-shadow .15s,filter .15s;
 }
 button:hover{transform:translateY(-2px);box-shadow:0 8px 18px rgba(139,124,246,.42);filter:brightness(1.06)}
 button:active{transform:translateY(0)}
 button.stop{background:linear-gradient(120deg,#ff6b8b,#e0355c)}
 button.ghost{background:linear-gradient(120deg,#b9a8e8,#8f9ce8)}
 button.tiny{padding:5px 11px;font-size:12px;margin:0 0 0 6px;border-radius:9px}
 button.filter-btn{background:rgba(255,255,255,.14);color:#5f5478;box-shadow:none;
   padding:6px 13px;font-size:12px;border-radius:10px}
 button.filter-btn.on{background:linear-gradient(120deg,#ff85b5,#a17cf8);
   color:#fff;box-shadow:0 3px 10px rgba(139,124,246,.35)}

 /* ---- 面板 / 日志 / 表格 ---- */
 #log{background:rgba(40,30,66,.9);color:#f0e9ff;border:2px solid var(--line);
   border-radius:16px;padding:14px;height:400px;overflow-y:auto;
   font-family:ui-monospace,Menlo,monospace;font-size:12px;white-space:pre-wrap;
   box-shadow:inset 0 2px 10px rgba(0,0,0,.2)}
 #tasks,#lj-rounds,.stat-table{width:100%;border-collapse:separate;border-spacing:0;
   background:var(--glass);border:2px solid var(--line);border-radius:16px;
   overflow:hidden;box-shadow:var(--shadow)}
 #tasks th,#tasks td,#lj-rounds th,#lj-rounds td,
 .stat-table th,.stat-table td{text-align:left;padding:9px 11px;font-size:13px;
   border-bottom:1px solid var(--line)}
 #tasks th,#lj-rounds th,.stat-table th{color:var(--ink);font-weight:700;
   background:linear-gradient(180deg,rgba(255,111,165,.14),rgba(139,124,246,.12))}
 #tasks td.cmd,#lj-rounds td.cmd{font-family:ui-monospace,Menlo,monospace}
 #lj-rounds td.rank{color:var(--ink-soft);font-size:12px;line-height:1.6}
 .panel{background:var(--glass);border:2px solid var(--line);border-radius:18px;
   padding:18px;max-width:720px;box-shadow:var(--shadow);backdrop-filter:blur(8px)}
 .kv{margin:0 0 9px;font-size:14px;line-height:1.6}
 .kv code{font-family:ui-monospace,Menlo,monospace;background:rgba(139,124,246,.12);
   border:1px solid var(--line);border-radius:6px;padding:2px 6px;color:#7b52c9}

 /* ---- 表单控件 ---- */
 label.switch{display:block;margin:14px 0;font-size:14px}
 label.switch input{transform:scale(1.3);margin-right:8px;vertical-align:middle;accent-color:var(--accent)}
 input[type=text]{background:#fff;color:var(--ink);border:2px solid var(--line);
   border-radius:10px;padding:9px 12px;font-size:13px;width:220px;outline:none}
 input[type=text]:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(255,111,165,.18)}
 select{background:#fff;color:var(--ink);border:2px solid var(--line);
   border-radius:10px;padding:9px 12px;font-size:13px;margin-right:8px;outline:none}
 select.tiny{padding:5px 7px;font-size:13px;margin-right:4px}
 .chk{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.6);
   border:2px solid var(--line);border-radius:10px;padding:7px 12px;margin:0 8px 8px 0;
   font-size:13px;cursor:pointer;transition:border-color .15s,background .15s}
 .chk:hover{border-color:var(--accent);background:#fff}
 .chk input{transform:scale(1.15);margin:0;accent-color:var(--accent)}
 .at-row{display:flex;align-items:center;gap:3px;margin:0 0 6px}
 .slot-box{display:flex;flex-wrap:wrap;gap:7px;margin:8px 0}
 .slot{position:relative;display:inline-flex;align-items:center;justify-content:center;
   width:46px;height:40px;background:#fff;border:2px solid var(--line);
   border-radius:10px;font-size:13px;cursor:pointer;transition:all .15s}
 .slot.zh{width:auto;height:auto;min-height:40px;padding:6px 12px;font-size:12px;white-space:nowrap;gap:4px}
 .slot input{position:absolute;inset:0;opacity:0;cursor:pointer}
 .slot.on{border-color:var(--accent2);background:linear-gradient(135deg,#f0eaff,#e0f7f2);color:#7b52c9}
 .slot .ord{position:absolute;top:-7px;right:-7px;
   background:linear-gradient(120deg,#ff85b5,#a17cf8);color:#fff;border-radius:10px;
   font-size:10px;padding:0 6px;line-height:17px;box-shadow:0 2px 5px rgba(139,124,246,.3)}
 /* ---- 首页大卡片导航 ---- */
 .home-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap;margin-bottom:16px}
 .home-head h2{margin-bottom:4px}
 .home-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:16px;margin-bottom:6px}
 .home-card{position:relative;display:flex;align-items:center;gap:14px;min-height:126px;padding:20px;
   background:var(--glass);border:2px solid var(--line);border-radius:20px;cursor:pointer;
   box-shadow:var(--shadow);backdrop-filter:blur(8px);overflow:hidden;
   transition:transform .18s,box-shadow .18s,border-color .18s}
 .home-card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:6px;
   background:linear-gradient(180deg,var(--accent),var(--accent2))}
 .home-card:hover{transform:translateY(-4px);border-color:var(--accent);box-shadow:0 14px 32px rgba(124,90,190,.26)}
 .home-card.page{background:linear-gradient(125deg,rgba(255,190,220,.5),rgba(180,170,255,.36));
   background-color:rgba(255,255,255,.72)}
 .hc-icon{width:52px;height:52px;flex:none;display:flex;align-items:center;justify-content:center;
   font-size:28px;border-radius:16px;background:#fff;border:2px solid #fff;box-shadow:0 3px 10px rgba(90,60,150,.2)}
 .hc-body{min-width:0;flex:1}
 .hc-title{font-size:17px;font-weight:800;color:var(--ink);margin-bottom:6px}
 .hc-desc{font-size:12px;color:var(--ink-soft);line-height:1.5}
 .hc-meta{font-size:12px;color:var(--ink-soft);margin-top:8px}
 .hc-arrow{font-size:26px;color:var(--accent2);font-weight:800}
 .group-head{margin-bottom:14px}
 .crumb{margin-bottom:12px}
 .group-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(265px,1fr));gap:14px}
 .group-task{background:var(--glass);border:2px solid var(--line);border-radius:16px;padding:15px 17px;
   cursor:pointer;box-shadow:var(--shadow);transition:transform .15s,border-color .15s}
 .group-task:hover{transform:translateY(-2px);border-color:var(--accent)}
 .group-task.off{opacity:.72}
 .gt-name{font-size:15px;font-weight:800;color:var(--ink);margin-bottom:7px}
 .gt-cmd{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:var(--ink-soft);word-break:break-all}
 .gt-plan{font-size:12px;color:var(--ink-soft);margin-top:5px}
 .gt-status{font-size:12px;color:var(--ink-soft);margin-top:7px}
 pre{background:rgba(40,30,66,.9);color:#f0e9ff;border:2px solid var(--line);
   border-radius:14px;padding:12px;font-size:12px;white-space:pre-wrap;
   font-family:ui-monospace,Menlo,monospace}
 pre.res:empty{display:none}
 #tasks td,#tasks th{vertical-align:top}
 #tasks td.nw,#tasks th.nw{white-space:nowrap}
 #tasks td.why{min-width:230px;color:#5f5478}
 #tasks tbody tr{transition:background .15s}
 #tasks tbody tr:hover{background:rgba(255,111,165,.1)}
 .row{margin:12px 0}
</style>
</head>
<body>
<h1>黑神话控制台</h1>
<div class="tabs" id="tabs"></div>
<div id="panel"></div>
<script>
let TASKS = [], CUR = 'home', _ljSig = '', _hashDone = false;
let LOG_ROWS = [], LOG_FILTER = 'all';

async function loadTasks(){
  try{ const t = await (await fetch('/api/tasks')).json(); TASKS = t.tasks; }
  catch(e){}
  if (!_hashDone){
    _hashDone = true;
    let h = '';
    try{ h = decodeURIComponent(String(location.hash || '').slice(1)); }catch(e){ h = ''; }
    if (h && (['home','overview','logs','liujie','mission','stats'].indexOf(h) >= 0
              || TASKS.some(x => x.name === h) || CARD_GROUPS.some(g => g.id === h))) CUR = h;
  }
  buildTabs();
  render();
}

const TAB_AVATARS = {
  overview:'/assets/overview.png', logs:'/assets/logs.png',
  liujie:'/assets/liujie.png', mission:'/assets/mission.png'
};
// 新增页没有专属立绘时用 emoji，别和「日志」共用一个图标（2026-11-24）。
const TAB_EMOJI = {home:'🏠', logs:'📜', stats:'📈'};

// 2026-11-23：按功能分组的大卡片导航。37 个任务每个恰好归属一个分组。
const HOME_PAGES = [
  {id:'mission',   icon:'🌌', title:'秘境任务',   desc:'挂机探索 · 镇魂挑战 · 收益统计'},
  {id:'liujie',    icon:'🏆', title:'争霸榜首',   desc:'榜单记录 · 下一场预测 · 押注战绩'},
  {id:'stats',     icon:'📈', title:'阵灵与材料统计', desc:'阵灵掉落 · 觉醒进度 · 收益 · 阵法缺料'},
  {id:'logs',      icon:'📜', title:'运行日志',   desc:'任务执行、手动操作与拦截记录'},
  {id:'overview',  icon:'⚙️', title:'总览与设置', desc:'定时循环 · 批量操作 · 目标群校验'}
];
const CARD_GROUPS = [
  // 2026-12-09 用户：按玩法归类，争霸、副本、世界boss、资源分别入口。
  {id:'zhengba',  icon:'🏆', title:'争霸任务',   desc:'争霸交战 · 六界应援 · 六界榜单',
   tasks:['zhengba_a','liujie_support','liujie_record']},
  {id:'dungeon',  icon:'🗝️', title:'副本任务',   desc:'双修/副本轮换 · 副本收尾 · 打怪 · 合欢魔主 · 进度探测',
   tasks:['dungeon_loop','dungeon_close','daguai','hehuan_mozhu','progress_probe']},
  {id:'worldboss',icon:'⚔️', title:'世界Boss',  desc:'世界boss循环',
   tasks:['worldboss_loop']},
  {id:'daily',    icon:'🎁', title:'签到领奖',   desc:'每日签到 · 每日领奖 · 十级奖励',
   tasks:['daily_sign','daily_rewards','daily_level10']},
  {id:'resource', icon:'💎', title:'资源任务',   desc:'寻宝 · 轮回 · 财富台账 · 黑市 · 万灵探索',
   tasks:['spend_treasure','lunhui_boss','wealth_snapshot','heishi_scan','wanling']},
  {id:'zhenfa',   icon:'🔮', title:'阵法系统',   desc:'阵法检查 · 乾天阵材料 · 阵灵 · 一键觉醒 · 刻画 · 升级',
   tasks:['zhenfa_check','zhenfa_mats','zhenling_awaken','zhenfa_carve','zhenfa_upgrade']},
  {id:'growth',   icon:'⬆️', title:'养成升级',   desc:'一键升级 · 装备升级/强化 · 经验卡',
   tasks:['level_up','equip_upgrade','equip_strengthen','xp_card']},
  // 2026-12-09 用户：排位、飞升、擂台是三个不同玩法，不挤在一张卡里
  {id:'paiwei',   icon:'🥊', title:'排位挑战',   desc:'排位挑战 · 排位奖励',
   tasks:['paiwei_challenge','paiwei_reward']},
  {id:'feisheng', icon:'🕊️', title:'飞升台',     desc:'飞升台报名 · 对打 · 奖励',
   tasks:['feisheng_signup','feisheng_a','feisheng_reward']},
  {id:'letai',    icon:'🏟️', title:'擂台赛',     desc:'擂台赛报名 · 擂台进攻 · 战况查询',
   tasks:['letai_signup','letai_a','letai_status']},
  {id:'xiezu',    icon:'👹', title:'邪族与西行', desc:'邪族进攻领奖 · 西行闯劫 · 收尾领功德',
   tasks:['xiezu_a','xiezu_reward','xixing_nan','xixing_finish','xixing_reward']},
  {id:'jiuzhou',  icon:'🗺️', title:'九州系列',   desc:'赶路 · 进攻防守 · 奖励补领',
   tasks:['jiuzhou_go','jiuzhou_battle','jiuzhou_reward','jiuzhou_reward_late']}
];
function isGroup(id){ return CARD_GROUPS.some(g => g.id === id); }
function groupOf(name){ for (const g of CARD_GROUPS){ if (g.tasks.indexOf(name) >= 0) return g.id; } return ''; }
function inHomeNav(){ return CUR === 'home' || isGroup(CUR) || !!groupOf(CUR); }
function buildTabs(){
  const el = document.getElementById('tabs');
  // 2026-11-23：37 个任务收进首页分组卡片，顶部只留常用页导航。
  const items = [['home','首页'],['mission','秘境任务'],['stats','阵灵与材料'],['liujie','争霸榜首'],['logs','日志'],['overview','总览与设置']];
  el.innerHTML = items.map(([k,label]) => {
    const active = (k === 'home') ? inHomeNav() : (CUR === k);
    const avatar = TAB_AVATARS[k]
      ? `<img src="${TAB_AVATARS[k]}" alt="">`
      : `<span style="font-size:18px">${TAB_EMOJI[k]||'📜'}</span>`;
    return `<button class="tab${active?' active':''}" onclick="switchTab('${k}')">${avatar}${label}</button>`;
  }).join('');
}

function switchTab(k){
  CUR = k; zhDirty = false; replyDirty = false;
  // 记进地址栏：刷新/切回浏览器标签时还停在原来那一页
  try{ if (location.hash !== '#' + k) history.replaceState(null, '', '#' + k); }catch(e){}
  buildTabs(); render();
}

async function post(p, body){
  const ctrl = new AbortController();
  const timer = setTimeout(()=>ctrl.abort(), 30000);
  try{
    const r = await fetch(p, {method:'POST', headers:{'Content-Type':'application/json'}, body: body?JSON.stringify(body):null, signal: ctrl.signal});
    return await r.json();
  }catch(e){
    toast('无法连接控制台服务（可能刚重启），请刷新页面');
    throw e;
  }finally{ clearTimeout(timer); }
}

let _toastTimer = null;
function toast(msg, ok){
  let el = document.getElementById('toast');
  if (!el){
    el = document.createElement('div');
    el.id = 'toast';
    el.style.cssText = 'position:fixed;left:50%;top:16px;transform:translateX(-50%);color:#fff;padding:10px 18px;border-radius:8px;font-size:13px;z-index:99;display:none;max-width:80%';
    document.body.appendChild(el);
  }
  // 成功用绿色、失败用红色：停止要等线程收尾，没有反馈会被当成「按钮没反应」
  el.style.background = ok ? '#16a34a' : '#dc2626';
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(()=>{ el.style.display = 'none'; }, 4000);
}

function onApi(p, btn, okMsg){
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = old + '中…';
  post(p).then(r => {
    if (r && r.ok === false) toast('操作未生效：可能上个动作还没结束，稍等再点');
    else if (okMsg) toast(okMsg, true);
    // 停止接口回 running=false 才算真停；仍 true 说明线程还卡在长任务里
    if (r && r.running === true) toast('定时循环还在收尾，稍等几秒再看状态');
    // 秘境那一步没在 8 秒内做完：已置停止标志，不会再发新指令，只等当前回复
    if (r && r.mission_stopped === false) toast('秘境还有一步没做完，几秒后自动停（不会再发新指令）', true);
  }).finally(()=>{
    btn.disabled = false;
    btn.textContent = old;
    refreshDynamic();
  });
}

function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function rowByName(name){ return TASKS.find(t => t.name === name); }

function render(){
  const p = document.getElementById('panel');
  if (CUR === 'liujie') _ljSig = '';   // tab 重绘后强制拉一次榜单数据
  if (CUR === 'home') p.innerHTML = homeHtml();
  else if (isGroup(CUR)) p.innerHTML = groupHtml(CUR);
  else if (CUR === 'overview') p.innerHTML = overviewHtml();
  else if (CUR === 'logs') p.innerHTML = logsHtml();
  else if (CUR === 'liujie') p.innerHTML = liujieHtml();
  else if (CUR === 'mission') p.innerHTML = missionHtml();
  else if (CUR === 'stats') p.innerHTML = statsPageHtml();
  else p.innerHTML = taskHtml(rowByName(CUR));
  if (CUR === 'overview'){ loadTarget(); loadAutoUpdate(); }
  refreshDynamic();
}

// 2026-12-09 用户：摘星任务从「副本与资源」里拿出来，每个任务单独一张卡；
// 其余归属同一功能的任务仍然合并成分组卡（全部拆开太细、不好找）。
// 2026-12-09 用户：乱斗报名与四技能也在首页独立显示，不收进争霸分组。
// 2026-12-15 用户：灵植园从资源任务拆出，在首页独立显示。
const SOLO_TASKS = ['spend_zhaixing','zhaixing_tower','luandou_signup','luandou_a','garden_care'];
function taskCardHtml(n){
  const r = rowByName(n);
  if (!r) return '';
  const off = r.enabled === false;
  return `<div class="group-task${off?' off':''}" onclick="switchTab('${n}')">
    <div class="gt-name">${esc(r.label||r.name)} <span class="${off?'bad':'ok'}">${off?'停用':'启用'}</span></div>
    <div class="gt-cmd">${esc(r.command)}</div>
    <div class="gt-plan">${esc(r.plan)}</div>
    <div class="gt-status" id="gt-due-${n}">${r.due?'可发送':esc(r.due_why)}${r.cap?' · 上限 '+r.cap:''} · 今日 ${r.today}</div>
  </div>`;
}

function homeHtml(){
  const pageCards = HOME_PAGES.map(x => `
    <div class="home-card page" onclick="switchTab('${x.id}')">
      <div class="hc-icon">${x.icon}</div>
      <div class="hc-body"><div class="hc-title">${x.title}</div><div class="hc-desc">${x.desc}</div></div>
      <div class="hc-arrow">›</div>
    </div>`).join('');
  const groupCards = CARD_GROUPS.map(g => {
    const ts = g.tasks.map(n => TASKS.find(t => t.name === n)).filter(Boolean);
    const on = ts.filter(t => t.enabled).length;
    const due = ts.filter(t => t.due).length;
    return `
    <div class="home-card" onclick="switchTab('${g.id}')">
      <div class="hc-icon">${g.icon}</div>
      <div class="hc-body">
        <div class="hc-title">${g.title}</div>
        <div class="hc-desc">${g.desc}</div>
        <div class="hc-meta">${ts.length} 项任务 · <span class="ok">${on} 启用</span>${due ? ` · <b>${due} 可发</b>` : ''}</div>
      </div>
      <div class="hc-arrow">›</div>
    </div>`;
  }).join('');
  // 摘星任务不归任何分组：每个任务单独一张卡，直接点进该任务详情页
  const soloCards = SOLO_TASKS.map(n => {
    const r = rowByName(n);
    if (!r) return '';
    const off = r.enabled === false;
    return `
    <div class="home-card" onclick="switchTab('${n}')">
      <div class="hc-icon">${n==='zhaixing_tower'?'🗼':n==='garden_care'?'🌱':'⭐'}</div>
      <div class="hc-body">
        <div class="hc-title">${esc(r.label||r.name)} <span class="${off?'bad':'ok'}">${off?'停用':'启用'}</span></div>
        <div class="hc-desc">${esc(r.command)} · ${esc(r.plan)}</div>
        <div class="hc-meta" id="gt-due-${n}">${r.due?'可发送':esc(r.due_why)}${r.cap?' · 上限 '+r.cap:''} · 今日 ${r.today}</div>
      </div>
      <div class="hc-arrow">›</div>
    </div>`;
  }).join('');
  return `<div class="home-head">
    <div><h2>功能导航</h2><div class="kv dim">摘星、乱斗与灵植园任务各自单独一张卡；其余任务按功能合并成分组卡，点卡片进详情。</div></div>
    <div><button onclick="onApi('/api/scheduler/start', this, '已启动：定时循环 + 秘境')">启动定时循环</button>
    <button class="stop" onclick="onApi('/api/scheduler/stop', this, '已停止：定时循环 + 秘境')">停止</button></div>
  </div>
  <div class="home-grid">${pageCards}${soloCards}${groupCards}</div>
  <div class="panel" style="margin-top:14px">
    <div class="kv"><b>定时循环</b> <span id="sched">—</span> · <b>今日已发</b> <span id="sentToday">—</span></div>
    <div class="kv dim">秘境任务随「启动定时循环」自动开跑，点「停止」会一起停（含正在发的指令）；停完再点启动即可恢复，不用单独去秘境页。更多批量操作与目标群设置见「总览与设置」卡片。</div>
  </div>`;
}

function groupHtml(gid){
  const g = CARD_GROUPS.find(x => x.id === gid);
  if (!g) return '<div class="panel">分组不存在</div>';
  const rows = g.tasks.map(taskCardHtml).join('');
  return `<div class="group-head">
    <button class="ghost" onclick="switchTab('home')">← 返回首页</button>
    <h2 style="display:inline-block;margin-left:10px">${g.icon} ${g.title}</h2>
    <div class="kv dim">${g.desc} · 点任一任务卡片进入详情（改时间点、启用开关、立即执行）。</div>
  </div>
  <div class="group-grid">${rows}</div>`;
}

function overviewHtml(){
  return `<div class="cards">
   <div class="card"><div class="label">定时循环</div><div class="value" id="sched">—</div></div>
   <div class="card"><div class="label">今日已发</div><div class="value" id="sentToday">—</div></div>
   <div class="card"><div class="label">任务数</div><div class="value">${TASKS.length}</div></div>
   <div class="card"><div class="label">已启用</div><div class="value">${TASKS.filter(t=>t.enabled).length}</div></div>
   <div class="card" style="cursor:pointer" onclick="switchTab('liujie')"><div class="label">争霸榜首 · 下次不押（点击查看历次）</div><div class="value" id="ov-exclude">—</div></div>
  </div>
  <div>
   <button onclick="onApi('/api/scheduler/start', this, '已启动：定时循环 + 秘境')">启动定时循环（自动带起秘境）</button>
   <button class="stop" onclick="onApi('/api/scheduler/stop', this, '已停止：定时循环 + 秘境')">停止定时循环</button>
  </div>
  <div class="kv dim">秘境任务随「启动定时循环」自动开跑，无需单独启动；今日已跑完停机后不会反复拉起。点「停止定时循环」会同时停秘境（等当前动作收尾后才返回，按钮会短暂显示「停止中…」）。只想保留秘境：停完再去秘境页点「重启秘境」。</div>
  <div class="panel" style="margin-top:10px;max-width:none">
   <h2>各微信号今日次数（本机台账）</h2>
   <div class="kv dim">每台按配置的<b>微信号昵称</b>把当日所有「有上限」的次数（打怪 / 合欢 / 世界boss召唤 / 摘星兑换 / 乱斗 / 西行 / 飞升 / 九州等）写进本机 <b>.wxmacro/task_counter.jsonl</b>，这里按当天汇总显示（次数 / 上限）。列随实际上报的计数自动增减；更新时间一直在动说明那个号还在跑。</div>
   <div style="overflow-x:auto">
   <table class="stat-table"><thead><tr><th>微信号</th><th class="nw">更新时间</th></tr></thead>
    <tbody id="cnt-body"><tr><td colspan="4" class="dim">加载中…</td></tr></tbody></table>
   </div>
   <div class="kv dim" id="cnt-note"></div>
   <div class="row" style="margin:8px 0 2px">
    <select id="cnt-force-task" style="min-width:200px"></select>
    <input type="text" id="cnt-force-inst" style="min-width:150px;margin:0"
           placeholder="微信号（留空=本机）">
    <input type="text" id="cnt-force-value" style="width:90px;margin:0" placeholder="次数">
    <input type="text" id="cnt-force-cap" style="width:110px;margin:0" placeholder="上限(可空)">
    <button onclick="saveCounterForce()">强制改台账数字</button>
   </div>
   <div class="kv dim">重启后次数没更新、或游戏里次数与台账对不上时，用这里手动改写：直接写本机 <b>task_counter.jsonl</b>（以本次为准，可以把虚高次数改小），不改 config.yaml，写完表格自动刷新。</div>
   <pre id="cnt-force-res" class="res"></pre>
  </div>
  <div class="panel" style="margin-top:10px">
   <h2>各微信号最近任务结论（本机台账）</h2>
   <div class="kv dim">每轮任务收尾都往 <b>game.ledger_event（ledger=task）</b> 写一条「发送 / 跳过 / 拒绝 + 原因」（同任务同结论 10 分钟只记一条）。某台机子「什么都不做」时看这里：<b>没有这个任务的行</b>＝没被调度（窗口/停用/线程停了）；<b>有行但 status=skipped</b>＝调度了却被拦，why 里写着原因。</div>
   <table class="stat-table"><thead><tr><th class="nw">时间</th><th>微信号</th><th>任务</th><th>结论</th><th>原因</th></tr></thead>
    <tbody id="tn-body"><tr><td colspan="5" class="dim">加载中…</td></tr></tbody></table>
   <div class="kv dim" id="tn-note"></div>
  </div>
  <div class="panel" style="margin-top:10px">
   <h2>目标群（发送前校验）</h2>
   <div class="kv dim">标题区命中任一勾选的群名才发送。勾选结果存在本机 .wxmacro 覆盖文件里，VM 同步代码不会冲掉。勾一个为「默认群」后，当前会话不在目标群时会自动切过去，切完重新校验，对不上仍然不发。候选里没有的群名可直接在下面输入，随保存一起加入白名单并勾选。</div>
   <div id="target-body"><span class="dim">加载中…</span></div>
   <div class="row" style="margin:6px 0 2px">
    <input type="text" id="tg-custom" style="flex:1;min-width:240px;margin:0"
           placeholder="手动输入群名（多个用逗号分隔），点「保存目标群设置」后生效"
           oninput="targetDirty=true">
   </div>
   <div class="kv"><b>默认群（自动切群的目标）</b><div id="tg-default-box" class="slot-box"></div></div>
   <label class="chk" style="margin-top:4px"><input type="checkbox" id="tg-auto" onchange="targetDirty=true"> 不在目标群时自动切到默认群</label>
   <div class="kv dim" id="tg-runtime"></div>
   <div class="row"><button onclick="saveTarget()">保存目标群设置</button></div>
   <pre id="target-res" class="res"></pre>
  </div>
  <div class="panel" style="margin-top:10px">
   <h2>软件自动更新</h2>
   <div class="kv dim" id="au-note">按小时、按天、按周、按月或指定时间自动拉取 GitHub 最新代码并重启控制台。保存后立即重建并验证系统任务。</div>
   <div class="row">
    <label class="kv" style="margin:0">更新频率
     <select id="au-frequency" onchange="AUTO_UPDATE_DIRTY=true;paintAutoUpdateFields()">
      <option value="hourly">每小时</option><option value="daily">按天</option>
      <option value="weekly">按周</option><option value="monthly">按月</option>
      <option value="once">按指定时间（单次）</option>
     </select>
    </label>
    <label class="kv" id="au-weekday-wrap" style="margin:0" hidden>星期
     <select id="au-weekday" onchange="AUTO_UPDATE_DIRTY=true">
      <option value="1">星期一</option><option value="2">星期二</option><option value="3">星期三</option>
      <option value="4">星期四</option><option value="5">星期五</option><option value="6">星期六</option>
      <option value="7">星期日</option>
     </select>
    </label>
    <label class="kv" id="au-month-day-wrap" style="margin:0" hidden>每月
     <input type="number" id="au-month-day" min="1" max="31" value="1" onchange="AUTO_UPDATE_DIRTY=true"> 日
    </label>
    <label class="kv" id="au-time-wrap" style="margin:0">执行时间
     <input type="time" id="au-time" step="60" onchange="AUTO_UPDATE_DIRTY=true">
    </label>
    <label class="kv" id="au-minute-wrap" style="margin:0" hidden>每小时第
     <input type="number" id="au-minute" min="0" max="59" value="0" onchange="AUTO_UPDATE_DIRTY=true"> 分钟
    </label>
    <label class="kv" id="au-once-at-wrap" style="margin:0" hidden>指定时间
     <input type="datetime-local" id="au-once-at" step="60" onchange="AUTO_UPDATE_DIRTY=true">
    </label>
   </div>
   <div class="row">
    <button id="au-save" onclick="saveAutoUpdate()">保存更新计划</button>
    <span class="dim">设置存进 .wxmacro，拉取代码不会覆盖；当月没有所选日期则当月跳过</span>
   </div>
   <pre id="au-res" class="res"></pre>
   <div class="kv dim" style="margin-top:8px">软件更新执行记录（最新在前）</div>
   <div id="au-log" class="kv dim">加载中…</div>
  </div>
  <table id="tasks">
   <thead><tr><th>任务</th><th>指令</th><th style="width:210px">计划</th><th class="nw">今日</th><th class="nw">上限</th><th class="nw">上次</th><th class="nw">开关</th><th style="width:100%">状态</th></tr></thead>
   <tbody>${TASKS.map(r => {
     let st = r.due ? '<span class="ok">可发送</span>' : esc(r.due_why);
     if (r.gate) st += ' · 门禁:' + esc(r.gate);
     return `<tr>` +
       `<td><a style="color:#93c5fd;cursor:pointer" onclick="switchTab('${r.name}')">${esc(r.label||r.name)}</a></td>` +
       `<td class="cmd">${esc(r.command)}</td><td>${esc(r.plan)}</td>` +
       `<td class="nw">${r.today}</td><td class="nw">${r.cap==null?'—':r.cap}</td><td class="nw">${esc(r.last||'—')}</td>` +
       `<td class="nw">${r.enabled?'<span class="ok">启用</span>':'<span class="bad">停用</span>'}</td><td class="why">${st}</td></tr>`;
   }).join('')}</tbody>
  </table>`;
}

function logsHtml(){
  return `<div class="panel" style="max-width:none">
   <h2>运行日志</h2>
   <div class="kv dim">任务执行、手动操作、异常，每 2 秒自动刷新，显示最近 200 条；<b>最新在最上面</b>，打开/刷新自动停在最新，往上翻历史时不会被拉回</div>
   <div class="row" style="margin:8px 0">
    <button class="filter-btn${LOG_FILTER==='all'?' on':''}" id="log-filter-all" onclick="setLogFilter('all')">全部</button>
    <button class="filter-btn${LOG_FILTER==='sent'?' on':''}" id="log-filter-sent" onclick="setLogFilter('sent')">只看发送</button>
    <button class="filter-btn${LOG_FILTER==='error'?' on':''}" id="log-filter-error" onclick="setLogFilter('error')">只看异常</button>
    <span class="kv dim" id="log-count" style="margin:0">—</span>
   </div>
   <pre id="log">加载中…</pre>
  </div>`;
}

const EV_LABEL = {
  task_fire:'任务', sent:'已发送', skipped_quiet:'静默跳过', guard_forbidden:'禁发拦截',
  guard_wrong_chat:'非目标群拦截', act_failed:'动作失败', dry_run:'试运行',
  halted_limit:'达上限停止', window_skip:'窗口外跳过', liujie_bet:'六界押注',
  pin_skipped:'置顶跳过', reply:'回复', restore_window:'还原窗口', routine:'例行',
  sched_crash:'异常', spend_check:'花钻检查', spend_result:'花钻结果', spend_skip:'花钻跳过',
  stopped:'已停止', 'waiting-window':'等待窗口', worldboss_attack:'世界boss攻击',
  worldboss_halt:'世界boss停止', worldboss_heal:'世界boss回血', worldboss_probe:'世界boss探测',
  worldboss_quota:'世界boss召唤上限', worldboss_paused_zhaixing:'世界boss暂停(摘星)',
  ui:'操作', layout_changed:'布局变化',
  xp_card:'经验卡', zhengba:'争霸', liujie_first:'六界榜首',
  liujie_winner_backfill:'榜首补录', auto_switch:'自动切群',
  support_first_random:'首场随机应援', predict_pick:'预测应援', mission:'秘境'
};

function fmtLogRow(e){
  const t = String(e.ts||'').slice(5,19).replace('T',' ');
  const label = EV_LABEL[e.event] || e.event || '';
  let s = t + '  ' + label;
  if (e.event === 'task_fire') s += ' ' + (e.task||'') + '：' + (e.status||'');
  if (e.event === 'liujie_first') s += ' ' + (e.name||'') + '（下次应援不押该组）';
  if (e.event === 'sent') s += ' ' + (e.task||'');
  const extra = e.why || e.command || e.detail || e.action || '';
  if (extra) s += '：' + extra;
  // 发送准确性（2026-12-15）：confirm.ok=false 就是「发了但没确认到」，
  // 必须显眼标出来，别让它混在正常发送里
  if (e.event === 'sent' && e.confirm && e.confirm.ok === false) s += '  ⚠未确认发送';
  return s;
}

// 「只看发送」：定时任务写 event=sent，秘境线程写 event=mission 且 detail 以「已发送」开头
function isSentLog(e){
  if (!e) return false;
  if (e.event === 'sent') return true;
  return e.event === 'mission' && String(e.detail || '').indexOf('已发送') === 0;
}

// newestAtTop=true：/api/logs 是「新的在前」，最新在顶部；false：秘境日志按时间正序，最新在底部。
// 只有用户仍停在「最新」位置才自动跟随；手动翻历史时保持原位，别每 2 秒把人拽回去。
function paintLog(el, text, newestAtTop){
  if (!el) return;
  const init = !el.dataset.logInit;
  const follow = init || (newestAtTop
      ? el.scrollTop <= 2
      : el.scrollHeight - el.scrollTop - el.clientHeight <= 2);
  if (el.textContent === text) { el.dataset.logInit = '1'; return; }
  const oldTop = el.scrollTop, oldH = el.scrollHeight;
  el.textContent = text;
  if (follow) el.scrollTop = newestAtTop ? 0 : el.scrollHeight;
  else if (newestAtTop) el.scrollTop = oldTop + (el.scrollHeight - oldH); // 顶部插了新行，保持原来那条可见
  el.dataset.logInit = '1';
}

// 异常筛选：事件名白名单 + 文本关键词双保险。
// 「输入框校验失败」这类没有独立 event 的异常，靠 why/detail 里的关键词命中。
const LOG_ERROR_EVENTS = ['sched_crash','act_failed','guard_forbidden','guard_wrong_chat',
  'halted_limit','waiting-window','window_skip','pin_skipped','spend_skip',
  'worldboss_halt','worldboss_heal','task_error','sched_error'];
const LOG_ERROR_WORDS = ['失败','异常','错误','拦截','没找到','找不到','未找到',
  '超时','崩溃','拒绝','不允许','未登录','等待窗口'];
function isErrorLog(e){
  const ev = String((e && e.event) || '');
  if (LOG_ERROR_EVENTS.indexOf(ev) >= 0) return true;
  if (/fail|error/i.test(String((e && e.status) || ''))) return true;
  const txt = fmtLogRow(e);
  return LOG_ERROR_WORDS.some(w => txt.indexOf(w) >= 0);
}

function setLogFilter(mode){
  LOG_FILTER = (mode === 'error' || mode === 'sent') ? mode : 'all';
  const a = document.getElementById('log-filter-all');
  const b = document.getElementById('log-filter-error');
  const c = document.getElementById('log-filter-sent');
  if (a) a.className = 'filter-btn' + (LOG_FILTER === 'all' ? ' on' : '');
  if (b) b.className = 'filter-btn' + (LOG_FILTER === 'error' ? ' on' : '');
  if (c) c.className = 'filter-btn' + (LOG_FILTER === 'sent' ? ' on' : '');
  const el = document.getElementById('log');
  if (el) delete el.dataset.logInit;  // 切筛选后重新贴最新，别沿用旧滚动位置
  renderLogRows();
}

function renderLogRows(){
  const log = document.getElementById('log');
  if (!log || CUR !== 'logs') return;
  const errs = LOG_ROWS.filter(isErrorLog);
  const sents = LOG_ROWS.filter(isSentLog);
  const rows = LOG_FILTER === 'error' ? errs
      : (LOG_FILTER === 'sent' ? sents : LOG_ROWS);
  paintLog(log, rows.map(fmtLogRow).join('\\n')
      || (LOG_FILTER === 'error' ? '（最近 200 条里没有异常）'
          : (LOG_FILTER === 'sent' ? '（最近 200 条里没有外发指令）' : '（暂无日志）')), true);
  const cnt = document.getElementById('log-count');
  if (cnt) cnt.textContent = '最近 ' + LOG_ROWS.length + ' 条，'
      + (LOG_FILTER === 'error' ? '异常 ' + rows.length + ' 条'
          : (LOG_FILTER === 'sent' ? '外发 ' + rows.length + ' 条'
              : '含异常 ' + errs.length + ' 条、外发 ' + sents.length + ' 条'));
}

async function fetchLogs(){
  try{
    const d = await (await fetch('/api/logs')).json();
    if (CUR !== 'logs' || !document.getElementById('log')) return;
    LOG_ROWS = d.logs || [];
    renderLogRows();
  }catch(e){}
}

function fmtScore(n){
  if (n == null) return '—';
  if (n >= 1e8) return (n / 1e8).toFixed(2) + '亿';
  if (n >= 1e4) return (n / 1e4).toFixed(1) + '万';
  return String(n);
}

// 金额格式（带正负号，1e8 折亿）：争霸收支可能是负数，不能用 fmtScore
function fmtMoney(n){
  if (n === null || n === undefined || n === '') return '—';
  const neg = n < 0;
  const a = Math.abs(n);
  let s;
  if (a >= 1e8) s = (a / 1e8).toFixed(2) + '亿';
  else if (a >= 1e4) s = (a / 1e4).toFixed(1) + '万';
  else s = String(a);
  return (neg ? '-' : '') + s;
}

// 争霸收支卡片：今日花 / 今日赢 / 今日净 / 累计（数据来自台账统计）
function paintLjStats(st){
  const l = (st && st.liujie) || {};
  const g = (st && st.gain) || {};
  const z = (st && st.zhenling) || {};
  set('lj-bet-today', fmtMoney(l.bet_today || 0), 'value');
  set('lj-win-today', fmtMoney(l.win_today || 0), 'value ' + ((l.win_today || 0) > 0 ? 'ok' : ''));
  const net = l.net_today || 0;
  set('lj-net-today', (net > 0 ? '+' : '') + fmtMoney(net), 'value ' + (net > 0 ? 'ok' : (net < 0 ? 'bad' : '')));
  const tn = l.net_total || 0;
  set('lj-all', fmtMoney(l.bet_total || 0) + ' / ' + fmtMoney(l.win_total || 0) + ' / '
      + (tn > 0 ? '+' : '') + fmtMoney(tn), 'value ' + (tn > 0 ? 'ok' : (tn < 0 ? 'bad' : '')));
  const mult = l.multiplier || 5;
  set('lj-stat-note',
      '口径：应援花费按每笔实际发出累加（含同场追加）；赢 = 押中第 1 名的场次金额 × ' + mult
      + '（游戏规则「仅第 1 名阵营返还个人应援金币 ×5」）；净 = 赢 − 花。'
      + '判定场次：胜 ' + (l.rounds_won || 0) + ' / 败 ' + (l.rounds_lost || 0) + '（今日）'
      + '　阵灵今日 ' + (z.count_today || 0) + ' 个　秘境今日金币 '
      + (g.has_today ? fmtMoney(g.gold_today) : '未查询'), 'kv dim');
}

function liujieHtml(){  return `<div class="cards">
   <div class="card"><div class="label">最近一场第 1 名</div><div class="value" id="lj-first">—</div></div>
   <div class="card"><div class="label">下一场预测应援</div><div class="value" id="lj-predict">—</div></div>
   <div class="card"><div class="label">下一场押注金额</div><div class="value" id="lj-amount">—</div></div>
   <div class="card"><div class="label">战绩 / 场次</div><div class="value" id="lj-count">—</div></div>
  </div>
  <div class="cards" style="margin-top:10px">
   <div class="card"><div class="label">今日应援（花）</div><div class="value" id="lj-bet-today">—</div></div>
   <div class="card"><div class="label">今日押中返还（赢）</div><div class="value" id="lj-win-today">—</div></div>
   <div class="card"><div class="label">今日净收益</div><div class="value" id="lj-net-today">—</div></div>
   <div class="card"><div class="label">累计应援 / 返还 / 净</div><div class="value" id="lj-all">—</div></div>
  </div>
  <div class="kv dim" id="lj-stat-note">—</div>
  <div class="panel" style="max-width:none">
   <h2>押注策略</h2>
   <div class="row" style="margin:6px 0">
    <select id="lj-strategy" onchange="saveLjStrategy(this)" style="min-width:220px">
     <option value="race">实战赛马（3场守擂+1场挑战）</option>
     <option value="adaptive">轮转自适应（连庄跟随/日内主导/连输切换）</option>
     <option value="auto">自动择优（按近期胜率）</option>
     <option value="follow">跟随上一场榜首</option>
     <option value="avoid">排除上一场榜首（旧）</option>
     <option value="off">不看榜首</option>
     <option value="predict">确定性预测打分</option>
    </select>
    <span class="kv dim" id="lj-strategy-hint" style="margin:0 0 0 8px">—</span>
   </div>
   <div class="kv dim" id="lj-strategy-stats" style="margin:4px 0">—</div>
   <div class="kv ok" id="lj-race-progress" style="margin:4px 0">赛马未启用</div>
   <div class="kv dim" id="lj-race-stats" style="margin:4px 0">—</div>
   <div class="kv dim">轮转自适应（2026-11-27 按 22 场回测改）：连庄期跟随榜首；轮转期按「今日夺冠次数」选（不再避开榜首——排除榜首 22 场只中 2 场，日内主导中 9 场）。连续输 4 场才切换策略，且只切到近期有正胜率的那格（池内不含「排除榜首」），赢一场自动恢复。自动择优：从 4 种策略里统计近期胜率（每策略满 2 场才参与）。固定策略（跟随/排除/不看/预测）是显式选择，连输不覆盖。实战赛马独立手动启用：默认 predict/follow/off 参赛，冠军3场后轮换挑战者，满6场且双指标超过才换擂。改完下一场应援立即生效，存进 state.json 不写 config.yaml。</div>
  </div>
  <div class="panel" style="max-width:none">
   <h2>预测依据</h2>
   <div class="kv" id="lj-reason">—</div>
   <div class="kv dim" id="lj-shared">—</div>
   <div class="kv dim" id="lj-rule">—</div>
   <div class="kv dim" id="lj-peer">—</div>
   <div class="kv dim" id="lj-scores">—</div>
  </div>
  <div class="panel" style="max-width:none">
   <h2>争霸历次记录</h2>
   <div class="kv dim">每个单数点 50 分发「六界榜单」后记下当场第 1 名、我押的阵营金额和输赢；下一场一律不押上场榜首。预测按历史夺冠热度 + 久未夺冠轮转 + 上期 2/3 名确定性打分（不随机）。旧存档由榜单原文补算，标「补算」。悬停行可看榜单原文，每 2 秒自动刷新。</div>
   <table id="lj-rounds">
    <thead><tr><th>时间</th><th>第 1 名</th><th>积分</th><th>当场完整排名</th><th>我押阵营 / 金额</th><th>结果</th></tr></thead>
    <tbody id="lj-body"><tr><td colspan="6" class="dim">加载中…</td></tr></tbody>
   </table>
  </div>`;
}

function liujieRows(d){
  return (d.rounds || []).map(r => {
    const rank = (r.ranked || []).map((x, i) => (i + 1) + '.' + esc(x.name) + ' ' + fmtScore(x.score)).join('　');
    const mark = r.recovered ? ' <span class="dim">(补算)</span>' : '';
    const firstCell = r.has_first ? '<b>' + esc(r.first) + '</b>' + mark
                                 : '<span class="dim">本场未识别</span>';
    const b = r.bet || {};
    const betCell = b.name ? esc(b.name) + ' · ' + fmtScore(b.amount) : '—';
    const result = r.scored === 'win' ? '<span class="ok">押中</span>'
                 : r.scored === 'lose' ? '<span class="bad">未押中</span>' : '—';
    return `<tr title="${esc(r.blob)}"><td>${esc(String(r.ts || '').replace('T', ' '))}</td>` +
      `<td>${firstCell}</td><td>${fmtScore(r.score)}</td>` +
      `<td class="rank">${rank || '本场榜单读不出（指令未发出或刚开新一轮）'}</td>` +
      `<td>${betCell}</td><td>${result}</td></tr>`;
  }).join('') || '<tr><td colspan="6" class="dim">（暂无榜单记录，等下一个单数点 50 分）</td></tr>';
}

async function fetchLiujie(){
  try{
    const d = await (await fetch('/api/liujie/rounds')).json();
    const sig = JSON.stringify(d);
    if (sig === _ljSig) return;      // 数据没变不重绘，避免每 2 秒闪一次
    _ljSig = sig;
    const top = d.latest_valid;
    const p = d.prediction || {};
    const s = d.stats || {};
    set('lj-first', top ? top.first + ' · ' + fmtScore(top.score) : '—', 'value');
    set('lj-predict', p.name ? p.name + (d.use_prediction ? '' : '（仅展示）') : '—',
        'value ' + (d.use_prediction ? 'ok' : ''));
    const tierName = ['低档', '中档', '满档'];
    const tierTxt = p.stake_tier == null ? (p.stake_low ? '（降档）' : '')
                  : (p.stake_tier >= 2 ? '' : '（' + tierName[p.stake_tier] + '）');
    set('lj-amount', p.amount == null ? '—' : fmtScore(p.amount) + tierTxt,
        'value' + (p.stake_low ? ' bad' : ''));
    set('lj-count', (s.wins || 0) + ' 胜 / ' + (s.losses || 0) + ' 负 · 命中率 '
        + (s.win_rate == null ? '—' : s.win_rate + '%') + ' · 共 '
        + (d.round_count == null ? '—' : d.round_count) + ' 场', 'value');
    set('lj-reason', (p.reason || '—') + (d.strategy === 'avoid' && p.exclude_name
        && p.exclude_name !== '—' ? '；下一场应援排除 ' + p.exclude_name : ''), 'kv');
    // 本机台账（2026-12-13 起不再共享数据库）：显示本机榜单张数与档位
    const sd = d.shared_db || {};
    const tierTxt2 = sd.tier == null ? '—' : (['100 万', '500 万', '1000 万'][sd.tier] || sd.tier);
    set('lj-shared', sd.on
        ? '本机台账：' + (sd.db || '') + ' · 本机 ' + (sd.instance || '?')
          + ' · 档位 ' + tierTxt2 + (sd.tier_by ? '（' + sd.tier_by + '）' : '')
          + ' · 已结算 ' + (sd.boards == null ? '—' : sd.boards) + ' 张'
        : '本机台账不可用（' + (sd.why || '未知') + '）',
        'kv dim' + (sd.on ? ' ok' : ' bad'));
    // 押注策略下拉：显示配置值（可能是 auto），hint 显示 auto 实际选中的策略
    const sel = document.getElementById('lj-strategy');
    const cfgStrat = d.strategy_config || d.strategy || 'auto';
    if (sel && cfgStrat && document.activeElement !== sel) sel.value = cfgStrat;
    const stratName = {auto:'自动择优', adaptive:'轮转自适应', race:'实战赛马',
                       follow:'跟随上一场榜首', avoid:'排除上一场榜首',
                       off:'不看榜首', predict:'确定性预测打分'};
    const lossTxt = (d.loss_streak || 0) >= 2 && d.loss_switch
        ? '（连输' + d.loss_streak + '场→切换' + (stratName[d.loss_switch] || d.loss_switch) + '）' : '';
    const stratTxt = '当前：' + (stratName[d.strategy] || d.strategy)
                   + (cfgStrat === 'auto' ? '（自动择优选中）' : '')
                   + (!lossTxt && cfgStrat === 'adaptive' && d.prediction && d.prediction.regime
                      ? '（' + (d.prediction.regime === 'rotation' ? '轮转期·日内主导'
                               : d.prediction.regime === 'streak' ? '连庄期·跟随' : '样本不足·跟随') + '）' : '')
                   + lossTxt;
    set('lj-strategy-hint', stratTxt + (d.strategy_override ? '（控制台覆盖）' : ''), 'kv dim');
    // 各策略近期胜率（auto 择优依据）
    const ss = d.strategy_stats || {};
    const order = ['follow','avoid','off','predict'];
    const rateTxt = order.map(k => {
      const s = ss[k] || {wins:0, losses:0, n:0};
      return (stratName[k] || k) + ' ' + s.wins + '胜' + s.losses + '负'
             + (s.n ? '(' + Math.round(s.wins * 100 / s.n) + '%)' : '(无样本)');
    }).join(' · ');
    set('lj-strategy-stats', '近期胜率：' + rateTxt, 'kv dim');
    const race = d.race || {};
    if (cfgStrat === 'race' && race.champion) {
      const phase = race.role === 'challenger' ? '第4场挑战'
                  : '守擂第' + race.cycle_position + '/3场';
      set('lj-race-progress', '冠军：' + (stratName[race.champion] || race.champion)
          + ' · 下一挑战者：' + (stratName[race.next_challenger] || race.next_challenger || '无')
          + ' · 3+1进度：' + phase + ' · 统一100万', 'kv ok');
      const rs = d.race_stats || {};
      const raceTxt = (race.pool || []).map(k => {
        const s = rs[k] || {n:0, wins:0, rate:0, score:0, avg_net:0};
        const net = Math.round(s.avg_net || 0);
        return (stratName[k] || k) + ' ' + s.n + '场/' + s.wins + '胜'
             + ' · 胜率' + Math.round((s.rate || 0) * 100) + '%'
             + ' · 平滑' + Math.round((s.score || 0) * 100) + '%'
             + ' · 场均净' + (net > 0 ? '+' : '') + fmtMoney(net);
      }).join('　');
      set('lj-race-stats', '真实近20场：' + raceTxt, 'kv dim');
    } else {
      set('lj-race-progress', '赛马未启用（手动选择「实战赛马」后下一场生效）', 'kv dim');
      set('lj-race-stats', '赛制：冠军连续3场，第4场由下一挑战者上场；挑战者满6场且平滑胜率、场均净收益同时超过冠军才换擂。', 'kv dim');
    }
    let rule = cfgStrat === 'race' ? '实战赛马：3场守擂+1场挑战'
             : d.strategy === 'follow' ? '跟随上一场榜首'
             : d.strategy === 'avoid'
               ? (d.skip_winner_on_append ? '首场+追加都排除榜首' : '仅首场排除榜首')
             : d.strategy === 'predict' ? '确定性预测打分（不看榜首）'
             : '不看榜首';
    if (cfgStrat === 'race') {
      rule += ' · 首押和追加统一100万 · 真实结算才推进 · 对家改押单独记录';
    } else {
      rule += ' · ' + (d.use_prediction ? '预测直接决定下注' : '旧随机策略')
            + ' · 三档 ' + fmtScore(d.bet_after_loss || 1000000) + ' / '
            + fmtScore(d.bet_win_min || 5000000) + ' / ' + fmtScore(d.bet_default)
            + '（赢升一档、输降一档，' + fmtScore(d.bet_default) + '封顶、'
            + fmtScore(d.bet_after_loss || 1000000) + '保底）';
    }
    set('lj-rule', rule, 'kv dim');
    // 对家（VM）避开提示：两台 VM 各写一份台账，逐台展示 + 合并避开
    const pr = p.peer || {};
    const peers = pr.peers || [];
    const peerParts = peers.map(x => {
      const who = x.side || 'vm';
      if (x.stale) return who + ':今天未押';
      const f = (x.factions || []).map(n => ({'妖':'妖族','佛':'佛教','道':'道教','巫':'巫教','神':'神族','龙':'龙族'}[n] || n)).join('/');
      return who + ':' + (f || '未押');
    });
    let peerTxt;
    if (!d.avoid_peer) {
      peerTxt = '对家避开：本机未开启（config liujie.avoid_peer）';
    } else if ((p.peer_excluded || []).length) {
      peerTxt = '对家已押 ' + p.peer_excluded.join('、') + '，本场改押 ' + (p.name || '—');
    } else if ((pr.bets || []).length) {
      peerTxt = '对家已押满全部候选，本场无法再避';
    } else if (pr.exists) {
      peerTxt = pr.stale ? '对家今天还没押（共享文件仍是旧的）' : '对家今天还没押';
    } else {
      peerTxt = '对家今天还没押（读不到共享文件）';
    }
    if (peerParts.length) peerTxt += '　【' + peerParts.join('　') + '】';
    set('lj-peer', peerTxt, 'kv dim');
    const sc = (p.scores || []).map(x => x.name + ' ' + x.score).join('　');
    set('lj-scores', sc ? '候选打分：' + sc : '—', 'kv dim');
    const body = document.getElementById('lj-body');
    if (body) body.innerHTML = liujieRows(d);
  }catch(e){}
}

// 秘境页只留「今日收益」卡片；收益明细 / 阵灵掉落 / 阵法缺料统一放「阵灵与材料」页（2026-12-17 去重）
function paintMissionStats(st, m){
  const g = (st && st.gain) || {};
  set('gain', g.has_today
      ? '金币 ' + fmtMoney(g.gold_today)
        + ((g.items_today || []).length ? ' · ' + g.items_today.length + ' 种材料' : '')
      : '—', g.has_today ? 'value ok' : 'value');
  paintWealthHourly(st);
  paintGoldshop(st);
}

// 金币收支（按小时）：相邻「财富」快照余额差值聚合，赚/花/净 + 攒到1亿估算
function fmtHours(h){
  if (h === null || h === undefined) return '—';
  if (h < 1) return Math.round(h * 60) + ' 分钟';
  if (h < 48) return h.toFixed(1) + ' 小时';
  return (h / 24).toFixed(1) + ' 天';
}
function paintWealthHourly(st){
  const w = (st && st.wealth_hourly) || {};
  const noData = () => {
    set('wh-current', '—', 'value');
    set('wh-today-earn', '—', 'value');
    set('wh-today-spend', '—', 'value');
    set('wh-today-net', '—', 'value');
    set('wh-rate', '', 'kv dim');
    set('wh-recent-note', '', 'kv dim');
    const b = document.getElementById('wh-hours-body');
    if (b) b.innerHTML = '<tr><td colspan="4" class="dim">暂无数据</td></tr>';
  };
  if (!w.has_data){
    set('wh-note', '还没有财富快照：wealth_snapshot 任务每小时发一次「财富」拍余额，拍够两次才开始算差值。', 'kv dim');
    noData();
    return;
  }
  const t = w.today || {};
  const l = w.last24h || {};
  const e = w.eta || {};
  set('wh-note', '口径：相邻两次「财富」快照的余额差值，正增量记赚、负增量记花，归属到后一条快照所在小时；余额下降含消费/押注等所有支出。', 'kv dim');
  set('wh-current', fmtMoney(w.current) + '（' + String(w.current_ts || '').slice(5, 16) + '）', 'value');
  set('wh-today-earn', '+' + fmtMoney(t.earned || 0), 'value ok');
  set('wh-today-spend', '-' + fmtMoney(t.spent || 0), 'value bad');
  const net = t.net || 0;
  set('wh-today-net', (net >= 0 ? '+' : '') + fmtMoney(net), 'value ' + (net >= 0 ? 'ok' : 'bad'));
  let rate = '近24h：赚 ' + fmtMoney(l.earned) + ' · 花 ' + fmtMoney(l.spent)
    + ' · 净 ' + fmtMoney(l.net) + '　毛收入速率 ' + fmtMoney(l.earn_rate) + '/h';
  if (e.gross_hours != null) rate += '　不花钱攒到1亿约 ' + fmtHours(e.gross_hours);
  if (e.net_hours != null) rate += '　维持当前消费约 ' + fmtHours(e.net_hours);
  else if ((l.net || 0) <= 0) rate += '　（净速率≤0，按当前消费节奏攒不到1亿）';
  set('wh-rate', rate, 'kv dim');
  const recent = w.recent || [];
  set('wh-recent-note', recent.length
    ? '最近 ' + recent.length + ' 个有数据的小时：' + recent.map(r =>
        r.label + '（赚' + fmtMoney(r.earned) + '/花' + fmtMoney(r.spent) + '）').join('　')
    : '', 'kv dim');
  const body = document.getElementById('wh-hours-body');
  if (body){
    // 2026-12-10 用户：金币收支表加日期、最新时间排最上，改渲染跨天的 recent。
    const rows = recent.slice().reverse().map(r => {
      return '<tr><td class="nw">' + esc(r.label) + ' 时</td>'
        + '<td class="nw">' + fmtMoney(r.earned) + '</td>'
        + '<td class="nw">' + fmtMoney(r.spent) + '</td>'
        + '<td class="nw ' + (r.net > 0 ? 'ok' : (r.net < 0 ? 'bad' : '')) + '">'
        + (r.net >= 0 ? '+' : '') + fmtMoney(r.net) + '</td></tr>';
    }).join('');
    body.innerHTML = rows || '<tr><td colspan="4" class="dim">暂无数据</td></tr>';
  }
}

// 金币商店购买记录：每次「金币购买#N / 购买灵植#…」成功记一笔（金额未知记 —）
function paintGoldshop(st){
  const s = (st && st.goldshop) || {};
  const body = document.getElementById('wh-shop-body');
  if (!s.has_data){
    set('wh-shop-line', '还没有购买记录（秘境通行令/双倍卡/灵植种子/驯灵符等购买成功后自动记）', 'kv dim');
    if (body) body.innerHTML = '<tr><td colspan="4" class="dim">暂无数据</td></tr>';
    return;
  }
  set('wh-shop-line', '今日 ' + (s.count_today || 0) + ' 笔'
      + (s.gold_today != null ? '　金币 ' + fmtMoney(s.gold_today) : '')
      + '　累计 ' + (s.count_total || 0) + ' 笔'
      + (s.gold_total != null ? ' · ' + fmtMoney(s.gold_total) : ''), 'kv dim');
  if (body){
    body.innerHTML = (s.purchases || []).map(r => {
      return '<tr><td class="nw">' + esc((r.ts || '').slice(0, 16)) + '</td>'
        + '<td>' + esc(r.item) + '</td>'
        + '<td class="nw">' + r.qty + '</td>'
        + '<td class="nw">' + (r.gold != null ? fmtMoney(r.gold) : '—') + '</td></tr>';
    }).join('') || '<tr><td colspan="4" class="dim">暂无数据</td></tr>';
  }
}

// 独立统计页：阵灵掉落 / 觉醒进度 / 秘境收益 / 阵法缺料（2026-11-24）
// 与秘境页共用 /api/status.stats 的同一份缓存，不新增接口。
function statsPageHtml(){
  return `<div class="cards">
   <div class="card"><div class="label">阵灵今日 / 累计</div><div class="value" id="st-ling-count">—</div></div>
   <div class="card"><div class="label">战报金币今日 / 累计</div><div class="value" id="st-ling-gold">—</div></div>
   <div class="card"><div class="label">今日秘境金币</div><div class="value" id="st-gain">—</div></div>
   <div class="card"><div class="label">今日材料种类</div><div class="value" id="st-mats-count">—</div></div>
  </div>
  <div class="row"><button onclick="askGain(this)">查今日收益</button>
   <span class="kv dim" style="margin:0">阵灵进度来自「阵灵进度记录」任务发的「装备」，觉醒操作仍由你本人决定。</span></div>
  <div class="panel" style="margin-top:10px">
   <h2>阵灵觉醒进度（最近一次快照）</h2>
   <div class="row"><button onclick="askZhenling(this)">发送「装备」查进度</button>
    <span class="kv dim" style="margin:0">发「装备」就能读到 10 槽觉醒进度；觉醒操作仍由你本人决定。</span></div>
   <div class="kv dim" id="st-progress-at">—</div>
   <table class="stat-table"><thead><tr><th>槽位</th><th>属性</th><th>阵灵</th><th>觉醒进度</th></tr></thead>
    <tbody id="st-progress-body"><tr><td colspan="4" class="dim">—</td></tr></tbody></table>
  </div>
  <div class="panel" style="margin-top:14px">
   <h2>阵灵掉落</h2>
   <div class="kv" id="st-ling-line">—</div>
   <div class="kv dim" id="st-ling-kinds">—</div>
   <table class="stat-table"><thead><tr><th>时间</th><th>来源</th><th>阵灵</th><th>个数</th><th>金币</th></tr></thead>
    <tbody id="st-drops-body"><tr><td colspan="5" class="dim">—</td></tr></tbody></table>
  </div>
  <div class="panel" style="margin-top:14px">
   <h2>今日秘境收益</h2>
   <div class="kv" id="st-gain-line">—</div>
   <div class="kv dim" id="st-gain-mats">—</div>
   <div class="kv dim" id="st-gain-days">—</div>
  </div>
  <div class="panel" style="margin-top:14px">
   <h2>阵法缺料（缺口大的界优先去）</h2>
   <div class="kv dim" id="st-zhenfa-hint">—</div>
   <table class="stat-table"><thead><tr><th>材料</th><th>现有 / 需求</th><th>缺</th><th>去哪打</th></tr></thead>
    <tbody id="st-zhenfa-mats-body"><tr><td colspan="4" class="dim">—</td></tr></tbody></table>
  </div>`;
}

function paintStatsPage(st, m){
  const g = (st && st.gain) || {};
  const z = (st && st.zhenling) || {};
  const pg = z.progress || {};
  m = m || {};
  set('st-ling-count', (z.count_today || 0) + ' / ' + (z.count_total || 0) + ' 个', 'value');
  set('st-ling-gold', fmtMoney(z.gold_today || 0) + ' / ' + fmtMoney(z.gold_total || 0), 'value');
  set('st-gain', g.has_today ? fmtMoney(g.gold_today) : '—', 'value ' + (g.has_today ? 'ok' : ''));
  set('st-mats-count', g.has_today ? ((g.items_today || []).length + ' 种') : '—', 'value');

  const pb = document.getElementById('st-progress-body');
  if (pg.has_data && (pg.pieces || []).length){
    set('st-progress-at', '快照：' + (pg.ts || pg.day || '—')
        + '　只记录进度，觉醒由你本人决定', 'kv dim');
    if (pb) pb.innerHTML = pg.pieces.map(it => {
      const v = it.progress;
      let cell = '<span class="dim">未读到</span>';
      if (typeof v === 'number'){
        const w = Math.max(0, Math.min(100, v));
        cell = '<span class="' + (v >= 80 ? 'ok' : (v < 30 ? 'bad' : '')) + '">' + v + '%</span>'
             + '<span style="display:inline-block;width:90px;height:7px;margin-left:8px;'
             + 'vertical-align:middle;border-radius:4px;background:rgba(143,131,171,.3)">'
             + '<span style="display:block;width:' + w + '%;height:100%;border-radius:4px;'
             + 'background:linear-gradient(90deg,#ff85b5,#a17cf8)"></span></span>';
      }
      return '<tr><td>#' + it.slot + '</td><td>' + esc(it.stat || '—') + '</td><td>'
           + esc(it.spirit || '—') + '</td><td>' + cell + '</td></tr>';
    }).join('');
  } else {
    set('st-progress-at', '还没有进度快照：点上方「发送装备查进度」立即发「装备」获取（或启用「一键觉醒阵灵」任务定时记录）', 'kv dim');
    if (pb) pb.innerHTML = '<tr><td colspan="4" class="dim">—</td></tr>';
  }

  set('st-ling-line', '今日 ' + (z.count_today || 0) + ' 个　累计 ' + (z.count_total || 0) + ' 个'
      + '　（战报附带金币 ' + fmtMoney(z.gold_today || 0) + '）', 'value');
  const kt = (z.kinds_today || []).map(x => x.kind + '×' + x.n).join('　');
  const ka = (z.kinds_total || []).map(x => x.kind + '×' + x.n).join('　');
  set('st-ling-kinds', '今日：' + (kt || '还没打到') + '　累计：' + (ka || '—'), 'kv dim');
  const db = document.getElementById('st-drops-body');
  if (db){
    const drops = (z.drops_today || []).slice(0, 20);
    db.innerHTML = drops.length ? drops.map(d =>
        '<tr><td>' + String(d.ts || '').slice(11, 19) + '</td><td>' + esc(d.boss || '扫荡')
        + '</td><td>' + esc(d.kind || '阵灵') + '</td><td>' + (d.n || 1)
        + '</td><td>' + fmtMoney(d.gold || 0) + '</td></tr>').join('')
      : '<tr><td colspan="5" class="dim">今天还没打到阵灵</td></tr>';
  }

  if (g.has_today){
    const t = g.today || {};
    set('st-gain-line', '金币 ' + fmtMoney(g.gold_today)
        + (t.exp ? '　经验 ' + fmtMoney(t.exp) : '')
        + (t.tag ? '（' + t.tag + ' 查询）' : ''), 'value ok');
    set('st-gain-mats', (g.items_today || []).map(x => x[0] + '×' + x[1]).join('　')
        || '这次回复里没读到材料清单（原文见日志）', 'kv dim');
    const ds = (g.days || []).map(d => d.day.slice(5) + ' ' + (d.gold == null ? '—' : fmtMoney(d.gold))).join('　');
    set('st-gain-days', '近 ' + (g.days || []).length + ' 天：' + (ds || '—')
        + '　合计 ' + fmtMoney(g.gold_recent || 0), 'kv dim');
  } else {
    set('st-gain-line', '今天还没查到', 'value');
    set('st-gain-mats', '每离开一个界会自动发「今日秘境收益」，也可点上方「查今日收益」立即查', 'kv dim');
    set('st-gain-days', '', 'kv dim');
  }

  const mats = (m.zhenfa_materials || []).slice().sort((a, b) => (b.short || 0) - (a.short || 0));
  const mb = document.getElementById('st-zhenfa-mats-body');
  if (mb){
    mb.innerHTML = mats.length ? mats.map(it => {
      const where = (it.realms || []).length ? it.realms.join('、')
                  : (it.source ? it.source + '（秘境打不到）' : '界域未读到');
      return '<tr><td>' + esc(it.material) + '</td><td>' + it.have + ' / ' + it.need
           + '</td><td class="bad">' + it.short + '</td><td>' + esc(where) + '</td></tr>';
    }).join('') : '<tr><td colspan="4" class="dim">今天还没查到</td></tr>';
  }
  const pr = (m.zhenfa_priority || []).join(' → ');
  set('st-zhenfa-hint', '优先界域：' + (pr || '—')
      + '　缺料多的界排前面，进秘境时按这个顺序挑。', 'kv dim');
}

function missionHtml(){
  return `<div class="cards">
   <div class="card"><div class="label">任务状态</div><div class="value" id="phase">—</div></div>
   <div class="card"><div class="label">界域 · 位置</div><div class="value" id="realm">—</div></div>
   <div class="card"><div class="label">本地探索</div><div class="value" id="explores">—</div></div>
   <div class="card"><div class="label">今日探索程度</div><div class="value" id="today">—</div></div>
   <div class="card"><div class="label">今日收益</div><div class="value" id="gain">—</div></div>
   <div class="card"><div class="label">阵法需求秘境</div><div class="value" id="zhenfa">—</div></div>
   <div class="card"><div class="label">镇魂目标</div><div class="value" id="targets">—</div></div>
  </div>
  <div class="kv dim">随「启动定时循环」自动开跑，无需单独启动；首页/总览点「停止」会连秘境一起停。下面这个是应急单停：停完秘境后定时循环仍在跑（其他任务照常）。因连续失败/通行令问题停机后，点「重启秘境」清掉停机标记再跑。</div>
  <div class="row" style="margin:10px 0">
   <span class="kv" style="margin:0">回复识别：只认 @ 我（</span>
   <input type="text" id="reply-names" style="width:300px;margin:0 8px" oninput="replyDirty=true"
          placeholder="如 @龙霸天（多个用逗号分隔；留空 = 回退 config.yaml）">
   <span class="kv" style="margin:0">）的回复块</span>
   <button onclick="saveReplyNames(this)" style="margin-left:8px">保存</button>
  </div>
  <div class="kv dim" id="replywho">—</div>
  <div>
   <button class="stop" onclick="onApi('/api/mission/stop', this, '秘境已停止')">停止秘境（应急）</button>
   <button onclick="onApi('/api/mission/start', this, '秘境已启动')">重启秘境（清停机标记）</button>
   <button onclick="onApi('/api/mission/reset_today', this, '今日界域台账已复位，可再点「重启秘境」')">重置今日台账</button>
   <button onclick="askToday(this)">查今日探索</button>
  </div>
  <div class="panel" style="margin-top:14px">
   <h2>金币收支（按小时）</h2>
   <div class="kv dim" id="wh-note">—</div>
   <div class="cards">
    <div class="card"><div class="label">当前余额</div><div class="value" id="wh-current">—</div></div>
    <div class="card"><div class="label">今日赚</div><div class="value" id="wh-today-earn">—</div></div>
    <div class="card"><div class="label">今日花</div><div class="value" id="wh-today-spend">—</div></div>
    <div class="card"><div class="label">今日净</div><div class="value" id="wh-today-net">—</div></div>
   </div>
   <div class="kv dim" id="wh-rate">—</div>
   <table class="stat-table">
    <thead><tr><th>时间</th><th>赚</th><th>花</th><th>净</th></tr></thead>
    <tbody id="wh-hours-body"><tr><td colspan="4" class="dim">—</td></tr></tbody>
   </table>
   <div class="kv dim" id="wh-recent-note"></div>
   <h2 style="margin-top:14px">金币商店购买记录</h2>
   <div class="kv dim" id="wh-shop-line">—</div>
   <table class="stat-table">
    <thead><tr><th>时间</th><th>物品</th><th>数量</th><th>金币</th></tr></thead>
    <tbody id="wh-shop-body"><tr><td colspan="4" class="dim">—</td></tr></tbody>
   </table>
  </div>
  <div class="panel" style="margin-top:14px">
   <h2>挑战镇魂</h2>
   <div class="kv dim">进传送阵时按这份配置打：点击下方编号 1~10 勾选要挑战的镇魂。保存后立即生效（不用重启秘境），存进 mission.json，重启控制台也不丢；一个都不勾再保存 = 撤回自己的配置，回退 config.yaml 的默认。</div>
   <div class="slot-box" id="zh-targets">${Array.from({length:10}, (_, i) => zhSlotHtml(i+1)).join('')}</div>
   <div class="row">
     <select id="zh-mode" onchange="zhDirty=true">
       <option value="all">循环重复打（忽略「打过了」）</option>
       <option value="once">清单里每个只打一遍</option>
       <option value="fill">打完清单再补 2~10</option>
     </select>
     <button onclick="saveZhenhun()">保存挑战镇魂</button>
   </div>
   <div class="kv dim" id="zh-hint">—</div>
   <pre id="zh-res" class="res"></pre>
  </div>
  <div class="kv dim" style="margin-top:10px">秘境详细日志见顶部「日志」页（可按「只看发送 / 只看异常」筛选）。</div>`;
}

const AT_HOURS = Array.from({length:24}, (_, i) => String(i).padStart(2,'0'));
const AT_MINS = ['00','05','10','15','20','25','30','35','40','45','50','55'];
let slotSeq = [];
let awakenSeq = [];
let strengthenSeq = [];
let equipSlots = [];

function atRowHtml(t){
  const parts = String(t || '08:00').split(':');
  const h = String(parts[0] || '08').padStart(2,'0');
  const m = String(parts[1] || '00').padStart(2,'0');
  const mins = AT_MINS.indexOf(m) >= 0 ? AT_MINS : AT_MINS.concat([m]).sort();
  return `<div class="at-row">` +
    `<select class="at-h tiny">${AT_HOURS.map(x => `<option value="${x}"${x===h?' selected':''}>${x} 时</option>`).join('')}</select>` +
    `<select class="at-m tiny">${mins.map(x => `<option value="${x}"${x===m?' selected':''}>${x} 分</option>`).join('')}</select>` +
    `<button class="ghost tiny" onclick="this.parentNode.remove()">删除</button></div>`;
}

function addAtRow(){
  const box = document.getElementById('t-at-rows');
  if (box) box.insertAdjacentHTML('beforeend', atRowHtml('08:00'));
}

function clearAtRows(){
  const box = document.getElementById('t-at-rows');
  if (box) box.innerHTML = '';
}

function slotHtml(n, order){
  return `<label class="slot${order>0?' on':''}" id="slot-${n}">` +
    `<input type="checkbox" ${order>0?'checked':''} onchange="toggleSlot(${n}, this.checked)">` +
    `${n}${order>0?`<span class="ord">${order}</span>`:''}</label>`;
}

// 一键觉醒阵灵：装备序号勾选（id 与阵法升级 slot 分开）
function awakenSlotHtml(n, order){
  return `<label class="slot${order>0?' on':''}" id="awaken-slot-${n}">` +
    `<input type="checkbox" ${order>0?'checked':''} onchange="toggleAwakenSlot(${n}, this.checked)">` +
    `${n}${order>0?`<span class="ord">${order}</span>`:''}</label>`;
}

function toggleAwakenSlot(n, on){
  if (on){ if (awakenSeq.indexOf(n) < 0) awakenSeq.push(n); }
  else { awakenSeq = awakenSeq.filter(x => x !== n); }
  for (let i = 1; i <= 10; i++){
    const el = document.getElementById('awaken-slot-' + i);
    if (!el) continue;
    const ord = awakenSeq.indexOf(i) + 1;
    el.classList.toggle('on', ord > 0);
    let badge = el.querySelector('.ord');
    if (ord > 0){
      if (!badge){ badge = document.createElement('span'); badge.className = 'ord'; el.appendChild(badge); }
      badge.textContent = ord;
    } else if (badge){ badge.remove(); }
  }
}

function strengthenSlotHtml(n, order){
  return `<label class="slot${order>0?' on':''}" id="strengthen-slot-${n}">` +
    `<input type="checkbox" ${order>0?'checked':''} onchange="toggleStrengthenSlot(${n}, this.checked)">` +
    `${n}${order>0?`<span class="ord">${order}</span>`:''}</label>`;
}

function toggleStrengthenSlot(n, on){
  if (on){ if (strengthenSeq.indexOf(n) < 0) strengthenSeq.push(n); }
  else { strengthenSeq = strengthenSeq.filter(x => x !== n); }
  for (let i = 1; i <= 14; i++){
    const el = document.getElementById('strengthen-slot-' + i);
    if (!el) continue;
    const ord = strengthenSeq.indexOf(i) + 1;
    el.classList.toggle('on', ord > 0);
    let badge = el.querySelector('.ord');
    if (ord > 0){
      if (!badge){ badge = document.createElement('span'); badge.className = 'ord'; el.appendChild(badge); }
      badge.textContent = ord;
    } else if (badge){ badge.remove(); }
  }
}

// 批量免费一键升级装备：序号勾选 1~14（无先后顺序，按序号升序发送）
function equipSlotHtml(n, on){
  return `<label class="slot${on?' on':''}" id="equip-slot-${n}">` +
    `<input type="checkbox" ${on?'checked':''} onchange="toggleEquipSlot(${n}, this.checked)">` +
    `${n}</label>`;
}

function toggleEquipSlot(n, on){
  if (on){ if (equipSlots.indexOf(n) < 0) equipSlots.push(n); }
  else { equipSlots = equipSlots.filter(x => x !== n); }
  equipSlots.sort((a, b) => a - b);
  const el = document.getElementById('equip-slot-' + n);
  if (el) el.classList.toggle('on', on);
}

// 挑战镇魂编号勾选芯片（复用 .slot 样式，id 独立避免和阵法 slot 冲突）
const ZHENHUN_BOSSES = {
  1: {boss:'乾天界主', array:'乾天阵', ling:'天罡阵灵'},
  2: {boss:'深海龙王', array:'兑泽阵', ling:'泽海阵灵'},
  3: {boss:'九阳火凰', array:'离火阵', ling:'九阳阵灵'},
  4: {boss:'雷神残影', array:'震雷阵', ling:'天雷阵灵'},
  5: {boss:'风神守灵', array:'巽风阵', ling:'扶摇阵灵'},
  6: {boss:'玄冥神兽', array:'坎水阵', ling:'玄冥阵灵'},
  7: {boss:'玄武残魂', array:'艮山阵', ling:'玄武阵灵'},
  8: {boss:'地母守护者', array:'坤地阵', ling:'大地阵灵'},
  9: {boss:'长生古神', array:'生门阵', ling:'万象阵灵'},
  10: {boss:'天机老人', array:'开门阵', ling:'破界阵灵'}
};
function zhSlotHtml(n){
  const b = ZHENHUN_BOSSES[n] || {};
  const label = b.boss ? `${n} ${b.boss}（${b.ling}）` : `${n}`;
  const tip = b.boss ? `${b.boss}（${b.array}）→ ${b.ling}` : '';
  return `<label class="slot zh" id="zh-slot-${n}" title="${tip}">` +
    `<input type="checkbox" value="${n}" onchange="zhDirty=true; this.parentElement.classList.toggle('on', this.checked)">` +
    `${label}</label>`;
}

// 轮询回填镇魂勾选态（不触发 zhDirty）
function setZhTargets(targets){
  const want = new Set((targets || []).map(x => Number(x)));
  for (let n = 1; n <= 10; n++){
    const el = document.getElementById('zh-slot-' + n);
    if (!el) continue;
    const inp = el.querySelector('input');
    const on = want.has(n);
    if (inp) inp.checked = on;
    el.classList.toggle('on', on);
  }
}

function toggleSlot(n, on){
  if (on){ if (slotSeq.indexOf(n) < 0) slotSeq.push(n); }
  else { slotSeq = slotSeq.filter(x => x !== n); }
  for (let i = 1; i <= 10; i++){
    const el = document.getElementById('slot-' + i);
    if (!el) continue;
    const ord = slotSeq.indexOf(i) + 1;
    el.classList.toggle('on', ord > 0);
    let badge = el.querySelector('.ord');
    if (ord > 0){
      if (!badge){ badge = document.createElement('span'); badge.className = 'ord'; el.appendChild(badge); }
      badge.textContent = ord;
    } else if (badge){ badge.remove(); }
  }
}

function taskHtml(r){
  if (!r) return '<div class="panel">任务不存在</div>';
  slotSeq = (r.slots || []).slice();
  awakenSeq = (r.awaken_slots || []).slice();
  strengthenSeq = (r.strengthen_slots || []).slice();
  equipSlots = (r.equip_slots || []).slice();
  return `<div class="panel">
   <div class="crumb"><button class="ghost" onclick="switchTab('home')">🏠 首页</button>
    <button class="ghost" onclick="switchTab('${groupOf(r.name)||'home'}')">← 返回分组</button></div>
   <h2>${esc(r.label||r.name)}</h2>
   <div class="kv">指令：<code>${esc(r.command)}</code></div>
   <div class="kv">计划：${esc(r.plan)}</div>
   <div class="kv">今日 <b id="t-today">${r.today}</b> 次${r.cap?' / 上限 '+r.cap:''} · 上次发送：<span id="t-last">${esc(r.last||'—')}</span></div>
   <div class="kv">状态：<span id="t-due">—</span></div>
   <label class="switch"><input type="checkbox" id="t-enabled" ${r.enabled?'checked':''} onchange="markDirty()"> 启用（关闭后定时循环不发这个任务）</label>
   <div class="row">
     <div class="kv dim">启动时间：下拉选择，可加多个时间点；一个都不加 = 回退配置默认 ${esc((r.at_default||[]).join(' ') || '（无）')}${r.at_override?'　<span class="ok">· 已被覆盖</span>':''}</div>
     <div id="t-at-rows">${(r.at||[]).map(t => atRowHtml(t)).join('')}</div>
     <div class="row">
       <button class="ghost" onclick="addAtRow()">+ 添加时间点</button>
       <button class="ghost" onclick="clearAtRows()">清空（回退配置默认）</button>
       <button onclick="saveCfg('${r.name}')">保存</button>
     </div>
   </div>
   ${r.routine==='zhenfa' ? `<div class="row">
     <div class="kv dim">阵法升级顺序：点击勾选，编号=发送顺序（按点击先后）；一个不勾 = 用配置默认 ${esc((r.slots_default||[]).join(','))}</div>
     <div class="slot-box" id="t-slots">${Array.from({length:10}, (_, i) => slotHtml(i+1, (r.slots||[]).indexOf(i+1)+1)).join('')}</div>
     <div class="row"><button onclick="saveCfg('${r.name}')">保存升级顺序</button></div>
   </div>` : ''}
   ${r.routine==='zhenling_auto' ? `<div class="row">
     <h3>一键觉醒阵灵配置</h3>
     <div class="kv dim">流程：发「背包 阵灵」查数量 → 发「装备」查觉醒进度 → 只对进度 &lt; 阈值 且 对应阵灵 &gt; 保留量的序号发觉醒。任一查询读不出就整轮停手。</div>
     <div class="kv dim">装备序号：勾选要检查的槽位（按点击顺序）；一个不勾 = 用配置默认 ${esc((r.awaken_slots_default||[]).join(','))}</div>
     <div class="slot-box" id="t-awaken-slots">${Array.from({length:10}, (_, i) => awakenSlotHtml(i+1, (r.awaken_slots||[]).indexOf(i+1)+1)).join('')}</div>
     <div class="row">
       <label>使用阵灵数量 <input type="number" id="t-awaken-count" class="tiny" min="1" max="999" value="${r.awaken_count}"></label>
       <label>背包保留量（大于才觉醒） <input type="number" id="t-awaken-min-stock" class="tiny" min="0" max="9999" value="${r.awaken_min_stock}"></label>
       <label>进度上限（小于才觉醒，%） <input type="number" id="t-awaken-max-progress" class="tiny" min="0" max="100" value="${r.awaken_max_progress}"></label>
     </div>
     <div class="kv dim">配置默认：数量 ${r.awaken_count_default} · 保留 ${r.awaken_min_stock_default} · 进度 ${r.awaken_max_progress_default}%；清空输入框 = 回退默认</div>
     <div class="row"><button onclick="saveCfg('${r.name}')">保存觉醒配置</button></div>
   </div>` : ''}
   ${r.routine==='equip_strengthen' ? `<div class="row">
     <h3>装备专属强化配置</h3>
     <div class="kv dim">每轮先发「背包#强化石」读取专属强化石，再按勾选顺序平均分配次数；余数从第 1 优先级开始各加 1 次。数量读不出或为 0 时不发强化。</div>
     <div class="kv dim">装备序号（1~14）：点击顺序就是分配优先级；一个不勾 = 用配置默认 ${esc((r.strengthen_slots_default||[]).join(','))}</div>
     <div class="slot-box" id="t-strengthen-slots">${Array.from({length:14}, (_, i) => strengthenSlotHtml(i+1, (r.strengthen_slots||[]).indexOf(i+1)+1)).join('')}</div>
     <div class="row"><button onclick="saveCfg('${r.name}')">保存强化优先级</button></div>
   </div>` : ''}
   ${r.routine==='equip' ? `<div class="row">
     <h3>批量免费一键升级配置</h3>
     <div class="kv dim">装备序号：勾选要升级的槽位（1~14，按序号升序拼接成指令）；一个不勾 = 用配置默认 ${esc((r.equip_slots_default||[]).join(','))}</div>
     <div class="slot-box" id="t-equip-slots">${Array.from({length:14}, (_, i) => equipSlotHtml(i+1, (r.equip_slots||[]).indexOf(i+1)>=0)).join('')}</div>
     <div class="row"><button onclick="saveCfg('${r.name}')">保存装备升级序号</button></div>
   </div>` : ''}
   ${r.routine==='garden' ? `<div class="row">
     <h3>灵植园设置</h3>
     <div class="kv dim">种什么、买多少、每轮种几块都在这里改；留空/选「用配置默认」= 回退 config.yaml（当前默认：${esc(r.plant_default)} ${r.tier_default}阶 · 购买${r.seed_buy_default?'开':'关'} ${r.seed_qty_default}颗 · ${r.plant_lands_default>0?'每轮'+r.plant_lands_default+'块':'一键全种'}）。</div>
     <div class="row">
       <label>种植作物
         <select id="t-garden-plant">
           <option value="">用配置默认（${esc(r.plant_default)}）</option>
           ${(r.garden_plants||[]).map(x => `<option value="${x.name}" ${x.name===r.garden_plant?'selected':''}>${x.name}（${x.price}金币/颗 · ${x.hours}小时成熟）</option>`).join('')}
         </select>
       </label>
       <label>种子阶 <input type="number" id="t-garden-tier" class="tiny" min="1" max="9" value="${r.garden_tier}"></label>
     </div>
     <div class="kv dim">数量填 0 = 自动：一键模式按缺种子回执「需要X(当前Y)」补差、读不出按空地数；逐块模式按本轮剩余待种块数。土地档位必须不低于种子阶；购买指令自动跟随作物（序号 1聚灵草 2血灵花 3玄阳果 4九转莲）。</div>
     <label class="switch"><input type="checkbox" id="t-seed-buy" ${r.seed_buy?'checked':''}> 缺种子时自动购买（关闭=只记日志，不花金币）</label>
     <div class="row">
       <label>每次购买数量（颗，0=按空地自动） <input type="number" id="t-seed-qty" class="tiny" min="0" max="999" value="${r.seed_qty}"></label>
       <label>每轮种几块地（0=全部） <input type="number" id="t-plant-lands" class="tiny" min="0" max="24" value="${r.plant_lands}"></label>
     </div>
     <div class="row"><button onclick="saveCfg('${r.name}')">保存灵植园设置</button></div>
   </div>` : ''}
   <div class="row"><button class="ghost" onclick="runNow('${r.name}')">立即执行一次（真的发消息）</button></div>
   <pre id="t-res" class="res"></pre>
  </div>`;
}

function zhenfaText(m){
  const rs = (m.zhenfa_realms || []).join('、');
  const ms = (m.zhenfa_materials || []).map(x => x.material + ' ' + x.have + '/' + x.need).slice(0, 3).join('　');
  if (!rs && !ms) return '—';
  return (rs || '—') + (ms ? '（' + ms + '）' : '');
}

function zhenhunText(m){
  const z = m.zhenhun;
  if (!z) return (m.targets || []).map(t => '镇魂' + t.n).join('、') || '—';
  const src = (z.targets_source === 'ui' || z.mode_source === 'ui') ? '控制台配置' : '配置默认';
  const done = (m.targets || []).filter(t => t.done).map(t => '镇魂' + t.n);
  return z.targets.map(t => '镇魂' + t).join('、') + ' · ' + (z.mode_label || z.mode)
       + '（' + src + '）' + (done.length ? '　已打：' + done.join('、') : '');
}

let zhDirty = false;   // 用户改过挑战镇魂表单还没保存时，别被 2 秒轮询覆盖掉
let replyDirty = false; // 同上，回复识别的昵称输入框

// 争霸页「押注策略」：auto 自动择优 / follow / avoid / off / predict
async function saveLjStrategy(el){
  const want = el.value;
  try{
    const r = await post('/api/liujie/strategy', {strategy: want});
    if (r && r.ok === false){ toast(r.why || '保存失败'); return; }
    const name = {auto:'自动择优（按近期胜率）', adaptive:'轮转自适应',
                  race:'实战赛马（3场守擂+1场挑战）', follow: '跟随上一场榜首',
                  avoid: '排除上一场榜首', off: '不看榜首',
                  predict:'确定性预测打分'}[want] || r.strategy;
    toast('已生效：' + name + '（下一场应援开始按新策略选阵营）');
    _ljSig = '';        // 强制下一次轮询重绘，立刻看到新的预测阵营
    refreshDynamic();
  }catch(e){ toast('保存失败'); }
}

async function saveReplyNames(btn){
  const el = document.getElementById('reply-names');
  if (!el) return;
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '保存中…';
  try{
    const r = await post('/api/mission/reply', {mentions: el.value});
    if (r && r.ok === false){ toast(r.why || '保存失败'); return; }
    replyDirty = false;
    toast('已生效：只认 ' + ((r.mentions || []).join(' / ') || 'config.yaml 里的配置'));
    refreshDynamic();
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

function todayText(m){
  const t = m.today || {};
  if (!t.points) return '—';
  return t.realm + ' 已探索 ' + t.done + '/' + t.points + ' 点，共 '
       + t.explores + '/' + t.max_explores + ' 次';
}

function gainText(m){
  const g = m.gain || {};
  if (!g.summary) return '—';
  const when = [g.day ? g.day.slice(5) : '', g.tag || ''].filter(x => x).join(' ');
  return g.summary + (when ? '（' + when + '）' : '');
}

async function askGain(btn){
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '查询中…';
  try{
    const r = await post('/api/mission/gain', {});
    if (r && r.ok === false) toast(r.why || '查询没开始');
    else { toast('已发送「今日秘境收益」，几秒后自动刷新'); setTimeout(refreshDynamic, 600); }
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

async function askZhenling(btn){
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '发送中…';
  try{
    const r = await post('/api/mission/zhenling', {});
    if (r && r.ok === false) toast(r.why || '查询没开始');
    else { toast('已发送「装备」，几秒后自动刷新进度'); setTimeout(refreshDynamic, 600); }
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

async function askToday(btn){
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '查询中…';
  try{
    const r = await post('/api/mission/today', {});
    if (r && r.ok === false) toast(r.why || '查询没开始');
    else { toast('已发送「' + (r.cmd || '今日秘境') + '」，几秒后自动刷新'); setTimeout(refreshDynamic, 600); }
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

async function saveZhenhun(){
  const box = document.getElementById('zh-targets');
  const modeEl = document.getElementById('zh-mode');
  const res = document.getElementById('zh-res');
  // 从勾选芯片读出编号（升序），一个都不勾 = 空数组 = 撤销覆盖
  const targets = box
    ? Array.from(box.querySelectorAll('input:checked')).map(x => Number(x.value)).sort((a,b) => a-b)
    : [];
  if (!res) return;
  res.textContent = '保存中…';
  const r = await post('/api/mission/zhenhun', {
    targets: targets,   // 空 = 撤销覆盖
    mode: modeEl ? modeEl.value : ''
  });
  res.textContent = JSON.stringify(r, null, 2);
  if (!r.ok){ toast(r.why || '保存失败'); return; }
  zhDirty = false;
  toast('镇魂已生效：' + r.targets.join('、') + '（' + (r.mode_label || r.mode) + '）');
}

function markDirty(){}

async function saveCfg(name){
  const enEl = document.getElementById('t-enabled');
  const body = {enabled: enEl ? enEl.checked : true};

  const box = document.getElementById('t-at-rows');
  if (box){
    const at = Array.from(box.querySelectorAll('.at-row')).map(row =>
      row.querySelector('.at-h').value + ':' + row.querySelector('.at-m').value);
    body.at = at.length ? at : null;   // 一个都没选 = 撤销覆盖，回退 config.yaml
  }
  if (document.getElementById('t-slots')) body.slots = slotSeq.length ? slotSeq.slice() : null;
  // 2026-12-16 修复：body 的 key 必须是后端字段名，不能拿 DOM id 直接当 key
  // （否则 t-seed-qty 发到后端，后端找 seed_qty 永远找不到 → 数字框改了存不上）。
  const num = (id, key) => { const el = document.getElementById(id); if (!el) return;
    const v = String(el.value || '').trim(); body[key] = v === '' ? null : Number(v); };
  if (document.getElementById('t-awaken-slots')){
    body.awaken_slots = awakenSeq.length ? awakenSeq.slice() : null;
    num('t-awaken-count', 'awaken_count');
    num('t-awaken-min-stock', 'awaken_min_stock');
    num('t-awaken-max-progress', 'awaken_max_progress');
  }
  if (document.getElementById('t-strengthen-slots')){
    body.strengthen_slots = strengthenSeq.length ? strengthenSeq.slice() : null;
  }
  if (document.getElementById('t-equip-slots')){
    body.equip_slots = equipSlots.length ? equipSlots.slice() : null;
  }
  if (document.getElementById('t-seed-buy')){
    body.seed_buy = document.getElementById('t-seed-buy').checked;
    num('t-seed-qty', 'seed_qty');
    num('t-plant-lands', 'plant_lands');
    const pl = document.getElementById('t-garden-plant');
    if (pl) body.plant = pl.value || null;
    num('t-garden-tier', 'tier');
  }

  const r = await post('/api/tasks/' + encodeURIComponent(name) + '/cfg', body);
  await loadTasks();
  // 保存成功后重绘：输入框回显服务端真实值，避免「改了又变回」看不清到底存了什么
  if (r && r.ok && rowByName(name)) render();
  const res = document.getElementById('t-res');
  if (res) res.textContent = JSON.stringify(r, null, 2);
  const row = rowByName(name);
  toast('已保存' + (r && r.ok
        ? (row && row.routine==='garden' ? '：' + row.plan : '')
        : '：' + ((r && (r.why || r.error)) || '失败')));
}

async function runNow(name){
  const res = document.getElementById('t-res');
  res.textContent = '执行中…（发送+确认回执，可能需 10~60 秒）';
  const r = await post('/api/tasks/' + encodeURIComponent(name) + '/run', {execute:true});
  res.textContent = JSON.stringify(r, null, 2);
  await loadTasks();
}

let TARGET = null, targetDirty = false;

function targetChecked(){
  return Array.from(document.querySelectorAll('.tg-name:checked')).map(el => el.value);
}

function paintDefaultRadios(){
  const box = document.getElementById('tg-default-box');
  if (!box) return;
  const list = targetChecked();
  const cur = (TARGET && TARGET.default) || '';
  if (!list.length){ box.innerHTML = '<span class="dim">先勾选群名</span>'; return; }
  box.innerHTML = list.map(n =>
    `<label class="chk"><input type="radio" name="tg-default" value="${esc(n)}" ${n===cur?'checked':''} onchange="targetDirty=true"> ${esc(n)}</label>`
  ).join('');
}

function onTargetChange(){
  targetDirty = true;
  paintDefaultRadios();
}

function paintTargetPanel(){
  const el = document.getElementById('target-body');
  if (!el || !TARGET) return;
  const checked = new Set(TARGET.title_contains || []);
  const names = (TARGET.candidates || []).slice();
  for (const n of (TARGET.title_contains || [])) if (names.indexOf(n) < 0) names.push(n);
  el.innerHTML = names.length
    ? names.map(n => `<label class="chk"><input type="checkbox" class="tg-name" value="${esc(n)}" ${checked.has(n)?'checked':''} onchange="onTargetChange()"> ${esc(n)}</label>`).join('')
    : '<span class="dim">没有可选的群名：请先在 config.yaml 的 target.title_contains 里配置</span>';
  const auto = document.getElementById('tg-auto');
  if (auto) auto.checked = TARGET.auto_switch !== false;
  paintDefaultRadios();
  paintGroupRuntime();
}

// 群连续 180 秒无回复就换下一个群：把运行时状态显示出来，
// 方便一眼看出「现在在哪个群、已经沉默多久、上次换群是什么时候」。
function paintGroupRuntime(){
  const el = document.getElementById('tg-runtime');
  if (!el) return;
  const rt = (TARGET && TARGET.runtime) || {};
  const parts = [];
  if (rt.group) parts.push('当前群：' + rt.group);
  else parts.push('当前群：还没校验过');
  if (rt.limit_sec) parts.push(`连续无回复 ${rt.silent_sec || 0}/${rt.limit_sec} 秒`);
  if (rt.last_switch_at) {
    parts.push('上次换群：' + new Date(rt.last_switch_at * 1000).toLocaleTimeString()
               + (rt.last_switch_to ? ' → ' + rt.last_switch_to : ''));
  }
  el.textContent = TARGET.auto_switch === false
    ? '自动切群已关（群不回也不会换）'
    : parts.join(' ｜ ');
}

async function loadTarget(){
  if (targetDirty) return;   // 用户改过还没保存，别被轮询覆盖
  try{
    TARGET = await (await fetch('/api/target')).json();
  }catch(e){ return; }
  paintTargetPanel();
}

async function saveTarget(){
  const res = document.getElementById('target-res');
  // 2026-12-13 用户：群名除了勾选候选，也支持直接输入新群名，随保存一起进白名单。
  const extra = ((document.getElementById('tg-custom') || {}).value || '')
    .split(/[,，、;；]/).map(s => s.trim()).filter(Boolean);
  const names = Array.from(new Set(targetChecked().concat(extra)));
  const radio = document.querySelector('input[name=tg-default]:checked');
  const autoEl = document.getElementById('tg-auto');
  const auto = autoEl ? autoEl.checked : true;
  if (!names.length){ toast('至少勾选一个群名，或输入新群名'); return; }
  if (res) res.textContent = '保存中…';
  const r = await post('/api/target', {title_contains: names, default: radio ? radio.value : '', auto_switch: auto});
  if (res) res.textContent = JSON.stringify(r, null, 2);
  if (!r.ok){ toast(r.why || '保存失败'); return; }
  targetDirty = false;
  const customEl = document.getElementById('tg-custom');
  if (customEl) customEl.value = '';
  TARGET = Object.assign({}, TARGET, {
    title_contains: r.title_contains, default: r.default || '',
    auto_switch: r.auto_switch, candidates: r.candidates || TARGET.candidates
  });
  paintTargetPanel();
  toast('已保存 ' + names.length + ' 个群名' + (r.default ? '，默认群 ' + r.default : '') + (auto ? '，自动切群开' : '，自动切群关'));
}

let AUTO_UPDATE_DIRTY = false;
function paintAutoUpdateFields(){
  const el = document.getElementById('au-frequency');
  const frequency = el ? el.value : 'daily';
  const hourly = frequency === 'hourly';
  const weekly = frequency === 'weekly', monthly = frequency === 'monthly', once = frequency === 'once';
  const week = document.getElementById('au-weekday-wrap');
  const month = document.getElementById('au-month-day-wrap');
  const time = document.getElementById('au-time-wrap');
  const minute = document.getElementById('au-minute-wrap');
  const onceAt = document.getElementById('au-once-at-wrap');
  if (week) week.hidden = !weekly;
  if (month) month.hidden = !monthly;
  if (minute) minute.hidden = !hourly;
  if (time) time.hidden = once || hourly;
  if (onceAt) onceAt.hidden = !once;
}
function autoUpdateSummary(s){
  if (!s) return '';
  if (s.frequency === 'hourly') return '每小时第 ' + (s.minute == null ? 0 : s.minute) + ' 分钟';
  if (s.frequency === 'weekly') return '每周' + ('一二三四五六日'[Math.max(1, Number(s.weekday)||1)-1]) + ' ' + s.time;
  if (s.frequency === 'monthly') return '每月' + s.month_day + '日 ' + s.time;
  if (s.frequency === 'once') return '指定时间 ' + String(s.once_at || '').replace('T', ' ') + '（单次）';
  return '每天 ' + s.time;
}
async function loadAutoUpdate(){
  try{
    const d = await (await fetch('/api/update')).json();
    const s = d.schedule || {frequency:'daily', time:d.time || '04:00', minute:0, weekday:1, month_day:1, once_at:''};
    if (!AUTO_UPDATE_DIRTY){
      const minuteFallback = Number(String(s.time || '04:00').slice(3, 5)) || 0;
      const values = {'au-frequency':s.frequency, 'au-time':s.time,
                      'au-minute':s.minute == null ? minuteFallback : s.minute,
                      'au-weekday':s.weekday,
                      'au-month-day':s.month_day, 'au-once-at':s.once_at};
      Object.keys(values).forEach(id => {
        const el = document.getElementById(id);
        if (el && values[id] != null) el.value = values[id];
      });
    }
    paintAutoUpdateFields();
    const supported = !!d.supported;
    const btn = document.getElementById('au-save');
    if (btn) btn.disabled = !supported;
    const note = document.getElementById('au-note');
    if (note){
      if (!supported){
        note.innerHTML = 'macOS 端不做定时自动更新，请手动运行「拉取代码并重启.command」。';
      }else{
        note.innerHTML = '<b>' + esc(autoUpdateSummary(s)) + '</b> 自动拉取代码并重启控制台（计划任务 <b>'
          + esc(d.task) + '</b>）。错过计划时间后会尽快补跑；保存后立即重建并查询验证。';
      }
    }
    const logEl = document.getElementById('au-log');
    if (logEl){
      const runs = d.log || [];
      logEl.innerHTML = runs.length
        ? runs.map(r => '<div><b>' + esc(r.start) + '</b>' + (r.done ? ' → ' + esc(r.done) : '') + '　'
            + (r.ok ? '<span class="ok">成功</span>' : '<span class="bad">失败 rc=' + r.rc + '</span>') + '</div>').join('')
        : '<span class="dim">暂无执行记录（Windows 端自动更新后会写入）</span>';
    }
  }catch(e){ /* 控制台重启时静默，下一轮再来 */ }
}
async function saveAutoUpdate(){
  const res = document.getElementById('au-res');
  const frequency = document.getElementById('au-frequency').value;
  const onceAt = document.getElementById('au-once-at').value;
  const schedule = {frequency:frequency, time:document.getElementById('au-time').value,
    minute:Number(document.getElementById('au-minute').value),
    weekday:Number(document.getElementById('au-weekday').value),
    month_day:Number(document.getElementById('au-month-day').value), once_at:onceAt};
  if (frequency === 'once') schedule.time = onceAt ? onceAt.slice(11, 16) : '';
  if (!schedule.time && frequency !== 'hourly'){ toast(frequency === 'once' ? '请选择具体日期和时间' : '请选择更新时间'); return; }
  if (res) res.textContent = '保存中…';
  let r = null;
  try{ r = await post('/api/update', {schedule:schedule}); }
  catch(e){ if (res) res.textContent = String(e); return; }
  if (res) res.textContent = JSON.stringify(r, null, 2);
  if (!r || !r.ok){ toast((r && r.why) || '保存失败'); return; }
  AUTO_UPDATE_DIRTY = false;
  toast('已保存 ' + autoUpdateSummary(r.schedule || schedule) + (r.applied ? '，系统计划任务已重建并验证'
    : '；系统计划任务未更新：' + (r.why || '')), r.applied);
  loadAutoUpdate();
}

let _pollFails = 0;
// 服务重启自动刷新用：记下首次拿到的 boot_id，变了就说明后端换了新进程，
// 页面里的 HTML/JS 还是旧的，直接 location.reload() 一次拿新页面
let _bootId = '';
// 本机今日次数（.wxmacro/task_counter.jsonl）：10 秒一次
let _cntAt = 0;
// 台账列名的中文标签：优先用任务配置里的 label（/api/tasks），
// CNT_LABEL 只补历史/已改名的任务（旧版 hehuan、xixing_nan 等），最后才回退原名
const CNT_LABEL = {daguai:'打怪', hehuan:'合欢魔主', hehuan_mozhu:'合欢魔主',
  worldboss_summon:'世界boss召唤', zhaixing_exchange:'摘星兑换', luandou_a:'乱斗',
  xixing_nan:'西行闯劫难', xiezu_a:'邪族进攻', feisheng_signup:'飞升台报名',
  feisheng_a:'飞升台对打', jiuzhou_battle:'九州进攻/防守', letai_a:'擂台进攻',
  zhaixing_tower:'摘星楼爬塔'};
const cntLabel = k => {
  const t = (TASKS || []).find(x => x && x.name === k);
  return (t && t.label) || CNT_LABEL[k] || k;
};
// 表头列窄：去掉 label 里的括号补充（「西行收尾（22点领证道功德）」→「西行收尾」）
const cntHead = k => cntLabel(k).replace(/[（(].*$/, '');
async function loadCounters(force){
  if (!force && Date.now() - _cntAt < 10000) return;
  _cntAt = Date.now();
  // 表头用任务配置的中文 label；TASKS 还没拉到时先补一次，避免闪一下拼音
  if (!TASKS.length){ try{ await loadTasks(); }catch(e){ /* 下一轮再试 */ } }
  try{
    paintCounters(await (await fetch('/api/counters')).json());
  }catch(e){ /* 控制台重启时静默，下一轮再来 */ }
}
function paintCounters(d){
  const body = document.getElementById('cnt-body');
  const note = document.getElementById('cnt-note');
  if (!body) return;
  const rows = d.rows || [];
  if (!rows.length){
    body.innerHTML = '<tr><td colspan="4" class="dim">今天还没有次数台账'
      + (d.on ? '' : '（' + esc(d.why || '台账未加载') + '）') + '</td></tr>';
    if (note) note.textContent = '本机台账 + 各机上传快照（.wxmacro/log-upload）';
    fillCounterTaskOptions(null);
    return;
  }
  const by = {};
  const keys = [];
  rows.forEach(r => {
    (by[r.instance] = by[r.instance] || {})[r.task] = r;
    if (!keys.includes(r.task)) keys.push(r.task);
  });
  // 已知任务按固定顺序在前，其余按库里出现顺序补充；列名用中文标签
  const ordered = Object.keys(CNT_LABEL).filter(k => keys.includes(k))
    .concat(keys.filter(k => !(k in CNT_LABEL)));
  const head = '<tr><th>微信号</th>' + ordered.map(k => '<th class="nw">' + esc(cntHead(k))
    + '</th>').join('') + '<th class="nw">更新时间</th></tr>';
  const table = body.closest('table');
  if (table) { const thead = table.querySelector('thead'); if (thead) thead.innerHTML = head; }
  body.innerHTML = Object.keys(by).sort().map(inst => {
    const cells = ordered.map(k => {
      const r = by[inst][k];
      if (!r) return '<td class="nw dim">—</td>';
      return '<td class="nw">' + r.value + (r.cap != null ? ' / ' + r.cap : '') + '</td>';
    }).join('');
    const ats = ordered.map(k => by[inst][k] && by[inst][k].updated_at).filter(Boolean).sort();
    const last = ats.length ? String(ats[ats.length - 1]).replace('T', ' ').slice(0, 19) : '—';
    return '<tr><td>' + esc(inst) + '</td>' + cells + '<td class="nw dim">' + esc(last) + '</td></tr>';
  }).join('');
  if (note) note.textContent = '本机台账 + 各机上传快照（.wxmacro/log-upload）';
  fillCounterTaskOptions(ordered);
}
// 2026-12-18 用户：重启后次数台账没更新 —— 这里手动强制写数字（本机台账，以本次为准）
function fillCounterTaskOptions(keys){
  const sel = document.getElementById('cnt-force-task');
  if (!sel) return;
  let want = (keys && keys.length) ? keys.slice() : (TASKS || []).map(t => t && t.name);
  want = want.filter(Boolean);
  if (!want.length) return;
  const prev = sel.value;
  sel.innerHTML = want.map(k => '<option value="' + esc(k) + '">' + esc(cntLabel(k))
    + '</option>').join('');
  if (prev && want.includes(prev)) sel.value = prev;
}
async function saveCounterForce(){
  const box = document.getElementById('cnt-force-res');
  const task = (document.getElementById('cnt-force-task') || {}).value || '';
  const inst = ((document.getElementById('cnt-force-inst') || {}).value || '').trim();
  const value = ((document.getElementById('cnt-force-value') || {}).value || '').trim();
  const cap = ((document.getElementById('cnt-force-cap') || {}).value || '').trim();
  if (!task){ if (box) box.textContent = '先选任务'; return; }
  if (value === ''){ if (box) box.textContent = '次数先填数字'; return; }
  try{
    const r = await post('/api/counters/set', {task, instance: inst, value, cap});
    if (box) box.textContent = r.ok
      ? ('已写入：' + (r.instance || inst || '本机') + ' ' + cntLabel(r.task || task)
         + ' = ' + r.value + (r.cap == null ? '' : ' / ' + r.cap))
      : ('失败：' + (r.why || '未知原因'));
    if (r.ok) loadCounters(true);
  }catch(e){ /* post 里已提示连不上 */ }
}
// 本机最近任务结论（.wxmacro/task_notes.jsonl）：跟次数表同频刷新
let _tnAt = 0;
async function loadTaskNotes(force){
  if (!force && Date.now() - _tnAt < 10000) return;
  _tnAt = Date.now();
  try{
    paintTaskNotes(await (await fetch('/api/tasknotes')).json());
  }catch(e){ /* 控制台重启时静默，下一轮再来 */ }
}
const TN_STATUS = {sent:'已发', skipped:'跳过', refused:'拒绝', failed:'失败',
  halted:'停手', 'dry-run':'演练', stopped:'已停止'};
function paintTaskNotes(d){
  const body = document.getElementById('tn-body');
  const note = document.getElementById('tn-note');
  if (!body) return;
  const rows = d.rows || [];
  if (!rows.length){
    body.innerHTML = '<tr><td colspan="5" class="dim">还没有任务心跳'
      + (d.on ? '' : '（' + esc(d.why || '台账未加载') + '）')
      + '；任务跑一轮后会出现</td></tr>';
    if (note) note.textContent = '';
    return;
  }
  // 每台机子只看自己的最近几条：先把行按实例分组，再取每组前 6 条，避免
  // 一台刷得多的把另一台挤掉（这正是「某台啥都不做」看不出来的老问题）。
  const seen = {};
  const shown = [];
  rows.forEach(r => {
    const n = (seen[r.instance] = (seen[r.instance] || 0) + 1);
    if (n <= 6) shown.push(r);
  });
  shown.sort((a, b) => String(b.ts).localeCompare(String(a.ts)));
  body.innerHTML = shown.map(r => {
    const ts = String(r.ts || '').replace('T', ' ').slice(5, 19);
    const st = TN_STATUS[r.status] || r.status || '—';
    const bad = ['refused','failed','halted'].includes(r.status) ? ' bad'
      : (r.status === 'sent' ? ' ok' : '');
    return '<tr><td class="nw dim">' + esc(ts) + '</td><td>' + esc(r.instance)
      + '</td><td class="nw">' + esc(cntLabel(r.task)) + '</td><td class="nw"><span class="value'
      + bad + '">' + esc(st) + '</span></td><td class="dim">' + esc(r.why || '') + '</td></tr>';
  }).join('');
  if (note) note.textContent = '共 ' + rows.length + ' 条（每台最多显示最近 6 条）';
}
async function refreshDynamic(){
  try{
    _pollFails = 0;
    const s = await (await fetch('/api/status')).json();
    // 2026-12-13 用户：重启服务后要刷新浏览器页面 —— 这里自动做，不用再手动 F5。
    if (s.boot_id){
      if (!_bootId) _bootId = s.boot_id;
      else if (_bootId !== s.boot_id){ _bootId = s.boot_id; location.reload(); return; }
    }
    const m = s.mission;
    const se = s.scheduler.error;
    set('sched', s.scheduler.running ? '运行中' : ('未运行' + (se ? '：' + esc(se.why) : '')),
        s.scheduler.running ? 'value ok' : (se ? 'value bad' : 'value'));
    set('sentToday', s.sent_today == null ? '—' : s.sent_today, 'value');
    set('ov-exclude', s.liujie_exclude || '暂无榜单', 'value');
    if (CUR === 'overview'){
      loadTarget();
      loadCounters();
      loadTaskNotes();
    }
    set('phase', m.phase, 'value ' + (m.running ? 'ok' : (m.error ? 'bad' : '')));
    set('realm', m.realm + ' · ' + m.location, 'value');
    set('explores', m.explores == null ? '—' : (m.explores + ' / 3'), 'value');
    set('today', todayText(m), 'value');
    set('gain', gainText(m), 'value');
    set('zhenfa', zhenfaText(m), 'value');
    set('targets', zhenhunText(m), 'value');
    if (CUR === 'mission'){
      // 2026-11-23 17:50：把「只认哪个 @ 称呼」改成可配 —— 两台机器各配各的，
      // 配错（沿用对家的昵称）会一直读空，光看日志不好定位，直接在这里改
      const r = m.reply || {};
      const inp = document.getElementById('reply-names');
      if (inp && !replyDirty) inp.value = (r.mentions || []).join(',');
      const rw = document.getElementById('replywho');
      if (rw){
        const src = r.source === 'ui' ? '控制台' : 'config.yaml';
        rw.textContent = '当前生效：'
          + ((r.mentions || []).join(' / ') || '未配置（认任意 @ 行，容易读成别人的）')
          + '（来自' + src + '）；机器人昵称 ' + ((r.from || []).join(' / ') || '—')
          + '。@ 到别人的块整块丢弃，读空时日志会写「只读到 @xxx 的回复」。';
      }
    }
    if (m.zhenhun && CUR === 'mission'){
      const zm = document.getElementById('zh-mode');
      const zh = document.getElementById('zh-hint');
      if (!zhDirty){
        setZhTargets(m.zhenhun.targets);
        if (zm) zm.value = m.zhenhun.mode;
      }
      if (zh){
        let s = '当前生效：' + (m.zhenhun.targets_source === 'ui' ? '清单来自控制台' : '清单来自 config.yaml')
              + '，' + (m.zhenhun.mode_source === 'ui' ? '打法来自控制台' : '打法来自 config.yaml');
        if (m.zhenhun.mode === 'all' && m.zhenhun.targets.length){
          s += '；下一个是镇魂' + m.zhenhun.targets[m.zhenhun.cursor % m.zhenhun.targets.length];
        }
        zh.textContent = s;
      }
    }
    if (CUR === 'logs') fetchLogs();
    if (CUR === 'liujie'){ paintLjStats(s.stats); fetchLiujie(); }
    if (CUR === 'mission'){ paintMissionStats(s.stats, m); }
    if (CUR === 'stats'){ paintStatsPage(s.stats, m); }
    if (CUR === 'home' || isGroup(CUR)){
      // 首页只平铺摘星两张独立任务卡，其余在分组页里，各自刷新状态
      const names = (CUR === 'home') ? SOLO_TASKS
                                     : (CARD_GROUPS.find(g=>g.id===CUR)||{tasks:[]}).tasks;
      for (const n of names){
        const r = rowByName(n);
        if (r) set('gt-due-'+n, (r.due?'可发送':r.due_why)+(r.cap?' · 上限 '+r.cap:'')+' · 今日 '+r.today, null);
      }
    }
    if (CUR !== 'overview' && CUR !== 'mission' && CUR !== 'liujie'){
      const r = rowByName(CUR);
      if (r){
        const due = document.getElementById('t-due');
        if (due){
          due.innerHTML = r.due ? '<span class="ok">可发送</span>' : esc(r.due_why) + (r.gate ? ' · 门禁:' + esc(r.gate) : '');
          set('t-today', r.today, null);
          set('t-last', r.last || '—', null);
        }
      }
    }
  }catch(e){ if (++_pollFails === 3) toast('与控制台断开，正在重试…（服务可能重启了，恢复连接后页面会自动刷新）'); }
}

function set(id, text, cls){
  const el = document.getElementById(id);
  if (!el) return;
  if (document.activeElement !== el){ el.textContent = text; }
  if (cls) el.className = cls;
}

setInterval(refreshDynamic, 1000);
loadTasks();
</script>
</body>
</html>
"""


def clean_slots(values, hi=10):
    """阵法升级槽位顺序清洗：1~hi 整数（默认 1~10）、去重、保序；非法的丢弃。"""
    cleaned = []
    for x in values or []:
        try:
            v = int(str(x).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= v <= hi and v not in cleaned:
            cleaned.append(v)
    return cleaned


def clean_equip_slots(values):
    """装备升级槽位清洗：1~14 整数、去重、保序；非法的丢弃。"""
    cleaned = []
    for x in values or []:
        try:
            v = int(str(x).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= v <= 14 and v not in cleaned:
            cleaned.append(v)
    return cleaned


def clean_at(values):
    """启动时点清洗：只留合法 HH:MM，去重并按时间升序（下拉给的就是这个格式）。"""
    out, seen = [], set()
    for raw in values or []:
        m = re.match(r"^(\d{1,2}):(\d{1,2})$", str(raw).strip())
        if not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        val = "%02d:%02d" % (hh, mm)
        if val not in seen:
            seen.add(val)
            out.append(val)
    return sorted(out)


AUTO_UPDATE_TASK = "wxmacro-daily-update"
AUTO_UPDATE_TIME_FILE = "auto_update_time.txt"
AUTO_UPDATE_SCHEDULE_FILE = "auto_update_schedule.json"
AUTO_UPDATE_DEFAULT = "04:00"
AUTO_UPDATE_FREQUENCIES = ("hourly", "daily", "weekly", "monthly", "once")


def normalize_hhmm(value):
    """把 4:5 / 04:05 统一成 HH:MM；非法返回空串。"""
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", str(value or "").strip())
    if not m:
        return ""
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return ""
    return "%02d:%02d" % (hh, mm)


def normalize_local_datetime(value):
    """本地日期时间统一成 YYYY-MM-DDTHH:MM；非法返回空串。"""
    raw = str(value or "").strip().replace(" ", "T")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})T(\d{1,2}):(\d{1,2})$", raw)
    if not m:
        return ""
    try:
        dt = datetime(*(int(x) for x in m.groups()))
    except ValueError:
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M")


def _auto_update_int(value, default, low, high, label):
    if value is None or value == "":
        value = default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("%s应为 %d~%d 的整数" % (label, low, high))
    if not low <= number <= high:
        raise ValueError("%s应为 %d~%d 的整数" % (label, low, high))
    return number


def normalize_auto_update_schedule(value, require_future=False):
    """校验自动更新计划；require_future=True 时单次计划必须晚于现在。"""
    if not isinstance(value, dict):
        raise ValueError("自动更新计划必须是对象")
    raw = value
    frequency = str(raw.get("frequency") or "daily").strip().lower()
    if frequency not in AUTO_UPDATE_FREQUENCIES:
        raise ValueError("更新频率仅支持 hourly/daily/weekly/monthly/once")
    raw_time = raw.get("time")
    at = normalize_hhmm(raw_time)
    if raw_time not in (None, "") and not at:
        raise ValueError("时间格式应为 HH:MM（00:00~23:59）")
    once_at = normalize_local_datetime(raw.get("once_at"))
    if raw.get("once_at") not in (None, "") and not once_at:
        raise ValueError("指定时间格式应为 YYYY-MM-DD HH:MM")
    if not at:
        at = once_at[-5:] if once_at else AUTO_UPDATE_DEFAULT
    weekday = _auto_update_int(raw.get("weekday"), 1, 1, 7, "星期")
    month_day = _auto_update_int(raw.get("month_day"), 1, 1, 31, "每月日期")
    minute = _auto_update_int(raw.get("minute"), int(at[3:]), 0, 59, "每小时分钟")
    if frequency == "once":
        if not once_at:
            raise ValueError("请选择单次执行的具体日期和时间")
        if require_future:
            once_dt = datetime.strptime(once_at, "%Y-%m-%dT%H:%M")
            if once_dt <= datetime.now():
                raise ValueError("指定执行时间必须晚于当前时间")
    return {"frequency": frequency, "time": at, "minute": minute,
            "weekday": weekday, "month_day": month_day, "once_at": once_at}


def auto_update_schedule(cfg):
    """当前计划：JSON 覆盖 > 旧时间文件 > config.yaml；全部位于 .wxmacro。"""
    raw = cfg.raw.get("auto_update") or {}
    schedule = normalize_auto_update_schedule(raw)
    try:
        with open(os.path.join(cfg.state_dir, AUTO_UPDATE_TIME_FILE),
                  "r", encoding="utf-8") as fh:
            legacy_time = normalize_hhmm(fh.read())
        if legacy_time:
            schedule["time"] = legacy_time
            schedule["minute"] = int(legacy_time[3:])
    except OSError:
        pass
    try:
        with open(os.path.join(cfg.state_dir, AUTO_UPDATE_SCHEDULE_FILE),
                  "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        return normalize_auto_update_schedule(saved)
    except (OSError, ValueError, TypeError):
        return schedule


def auto_update_time(cfg):
    return auto_update_schedule(cfg)["time"]


def save_auto_update_time(cfg, value):
    """保存旧版纯时间配置，供已有安装脚本和首次迁移使用。"""
    val = normalize_hhmm(value)
    if not val:
        raise ValueError("时间格式应为 HH:MM（00:00~23:59）")
    os.makedirs(cfg.state_dir, exist_ok=True)
    path = os.path.join(cfg.state_dir, AUTO_UPDATE_TIME_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(val + "\n")
    try:
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(val + "\n")
        try:
            os.remove(tmp)
        except OSError:
            pass
    return val


def save_auto_update_schedule(cfg, value):
    """校验并原子保存完整计划，同时保留旧时间文件供升级过程使用。"""
    schedule = normalize_auto_update_schedule(value, require_future=True)
    os.makedirs(cfg.state_dir, exist_ok=True)
    path = os.path.join(cfg.state_dir, AUTO_UPDATE_SCHEDULE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(schedule, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    try:
        os.replace(tmp, path)
    except OSError:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(schedule, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        try:
            os.remove(tmp)
        except OSError:
            pass
    save_auto_update_time(cfg, schedule["time"])
    return schedule


def apply_auto_update_schedule(cfg, schedule):
    """保存后始终重建并查询验证任务，不再只改触发时间。"""
    if os.name != "nt":
        return {"applied": False,
                "why": "macOS 端不做定时自动更新，请手动运行「拉取代码并重启.command」"}
    normalize_auto_update_schedule(schedule)
    script = os.path.join(os.path.dirname(os.path.abspath(cfg.path)),
                          "install_daily_update.bat")
    if not os.path.exists(script):
        return {"applied": False, "why": "计划任务更新失败：缺少 install_daily_update.bat"}
    try:
        proc = subprocess.run(["cmd", "/c", script, "--quiet"],
                              cwd=os.path.dirname(script), capture_output=True,
                              text=True, errors="replace", timeout=60)
        detail = (proc.stdout or proc.stderr or "").strip()[-1200:]
        if proc.returncode == 0:
            return {"applied": True, "why": "", "detail": detail}
        return {"applied": False,
                "why": "计划任务更新失败：%s" % (detail or "未知原因"),
                "detail": detail}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"applied": False, "why": "计划任务更新失败：%s" % exc}


def apply_auto_update_time(cfg, value):
    schedule = auto_update_schedule(cfg)
    schedule["time"] = value
    return apply_auto_update_schedule(cfg, schedule)


def auto_update_runs(cfg, limit=50):
    """软件自动更新执行记录：读 .wxmacro/logs/hourly-update.log，
    提取每次执行的开始/结束时间与结果，最新在前。

    返回 [{start, done, rc, ok}]；无日志 / 读不出返回 []。"""
    path = os.path.join(cfg.state_dir, "logs", "hourly-update.log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    re_start = re.compile(
        r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] (?:auto|hourly) update: start")
    re_done = re.compile(
        r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] (?:auto|hourly) update: done rc=(-?\d+)")
    runs = []
    cur = None
    for line in text.splitlines():
        m = re_start.search(line)
        if m:
            cur = {"start": m.group(1), "done": None, "rc": None, "ok": None}
            continue
        m = re_done.search(line)
        if m and cur is not None:
            cur["done"] = m.group(1)
            cur["rc"] = int(m.group(2))
            cur["ok"] = cur["rc"] == 0
            runs.append(cur)
            cur = None
    runs.reverse()
    return runs[:limit]


PORT_FILE = "webui.port"


def port_file_path(cfg):
    """控制台真实监听端口落盘：端口从 8765 顺延时，启动脚本才知道该打开哪个页面。"""
    return os.path.join(cfg.state_dir, PORT_FILE)


def write_port_file(cfg, port):
    path = port_file_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(str(port))
    try:
        os.replace(tmp, path)  # 原子替换，避免脚本读到写了一半的端口
    except OSError:
        # macOS 沙盒/权限策略会拦截 os.replace 这类双路径操作（守护进程里更常见），
        # 降级为直接写目标文件：端口文件只有一个短数字，半写风险可忽略。
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(port))
        try:
            os.remove(tmp)
        except OSError:
            pass
    return path


def remove_port_file(cfg, port):
    """退出时只删自己写的那份，别误删后来另起的控制台服务留下的端口。"""
    path = port_file_path(cfg)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read().strip() == str(port):
                os.remove(path)
    except OSError:
        pass


def open_console(url):
    """自动打开控制台页面。macOS 用原生 open（后台/nohup 进程也能拉起默认浏览器）。"""
    if sys.platform == "darwin":
        try:
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(url))
    except Exception as exc:
        print("自动打开控制台页面失败：%s（可手动访问 %s）" % (exc, url), flush=True)
        return False


class Control:
    def __init__(self, cfg):
        self.cfg = cfg
        # 新建控制台按「未停止」对待：只有点过「停止」才关闭抢前台
        scheduler.act.set_activation_allowed(True)
        self.mission = Mission(cfg)
        self.sched_stop = threading.Event()
        self.sched_thread = None
        self.sched_lock = threading.Lock()
        # 旧版解析不了「xx.xx亿」积分，历史 liujie.jsonl 里 ranked 全是空。
        # 服务一启动就从台账补算最近一场榜首到 state，让重启后的第一场应援
        # 也能排除榜首（幂等；控制台「争霸榜首」页与调度读的是同一份状态）。
        try:
            scheduler.backfill_liujie_winner(self.cfg, safety.State(self.cfg))
        except Exception as exc:
            scheduler.record(self.cfg, "ui", action="liujie_backfill_failed", detail=str(exc))

    def mission_follows_scheduler(self):
        """用户 2026-11-22：秘境任务不需要单独启动，跟定时循环一起启停。

        不配 / 置 false 即回退到原来的手动「启动秘境任务」（安全回退；
        单测构造的精简配置没有 mission 段，也不会误起真实秘境线程）。
        """
        raw = self.cfg.raw.get("mission") or {}
        return raw.get("follow_scheduler", False) is True

    def _auto_start_mission(self, new_day_only=False):
        """幂等带起秘境；new_day_only 时只恢复昨日已完成的秘境。"""
        finished = getattr(self.mission, "_finished", False)
        rec = self.mission.data.get("realm_today") or {}
        day = rec.get("day")
        is_new_day = bool(day) and day != time.strftime("%Y-%m-%d")
        if new_day_only and not (finished and is_new_day):
            return False
        if finished:
            if not is_new_day:
                # 当日界域全进完 / 金币不足 / 连续失败停机后，别因为再点一次
                # 「启动定时循环」就把「秘境」「进入秘境#X」重新刷一遍
                scheduler.record(self.cfg, "ui", action="mission",
                                 detail="秘境已停机，随定时循环自动启动跳过")
                return False
            # 昨日收工线程可能刚退出，等它彻底退场后再起，失败则下个 tick 重试。
            th = getattr(self.mission, "thread", None)
            if th and th.is_alive():
                return False
            self.mission.reset_today()
            scheduler.record(self.cfg, "ui", action="mission",
                             detail="秘境跨天自动重置今日界域台账")
        return self.start_mission(auto=True)

    def start_mission(self, auto=False):
        # 与定时循环一致：启动秘境才恢复抢前台（自动带起时启动入口已恢复过）
        scheduler.act.set_activation_allowed(True)
        # 可与定时循环并行（act.SEND_LOCK 串行「发指令+读回复」事务）
        ok = self.mission.start()
        if auto:
            detail = "随定时循环自动启动秘境任务" if ok else "秘境任务已在运行，自动启动跳过"
        else:
            detail = "启动秘境任务" if ok else "秘境任务已在运行"
        scheduler.record(self.cfg, "ui", action="mission", detail=detail)
        return ok

    def stop_mission(self):
        # 2026-11-23 用户：「停止按钮不起作用」。旧版把 mission.stop() 丢进后台线程
        # 就返回 —— 页面立刻翻成「已停止」，线程却还在「发指令+读回复」里继续操作
        # 微信。改成同步等它退场（Mission.stop 内部最多 8 秒），页面状态和实际一致。
        # 2026-12-08：定时循环没在跑时，停秘境就等于全部停了，也不再抢前台。
        if not (self.sched_thread and self.sched_thread.is_alive()):
            scheduler.act.set_activation_allowed(False)
        done = self.mission.stop()
        detail = "停止秘境任务" if done else "停止秘境任务（当前动作收尾中）"
        scheduler.record(self.cfg, "ui", action="mission", detail=detail)
        return {"ok": True, "stopped": bool(done),
                "phase": self.mission.snapshot()["phase"]}

    def reset_mission_today(self):
        """秘境页「重置今日台账」：清掉误判的 blocked，不用重启服务就能再进这些界。"""
        out = self.mission.reset_today()
        scheduler.record(self.cfg, "ui", action="mission",
                         detail="重置今日界域台账（清掉：%s）" %
                                ("、".join(out.get("cleared") or []) or "无"))
        return out

    def reload_cfg(self):
        """停止/启动定时循环时热加载 config.yaml，改任务不必重启整个服务。

        只换 cfg 引用，不重建 Mission（秘境线程可能正在跑，状态不能丢）；
        config 写坏了就沿用旧配置，保证现有调度不受影响。
        Mission 持有的是创建时的 cfg 引用，这里一并换掉：白名单/任务改动
        无需中断正在跑的秘境，也无需重启整个服务。
        """
        try:
            fresh = Config.load(self.cfg.path)
        except Exception as exc:
            scheduler.record(self.cfg, "ui", action="cfg_reload_failed", detail=str(exc))
            return False
        self.cfg = fresh
        if hasattr(self, "mission"):
            self.mission.cfg = fresh
        return True

    def _bring_wechat_front(self):
        """点「启动」时把微信切回前台（停止后默认不再自动抢前台）。
        失败只记台账，不影响启动。"""
        try:
            ok, msg = scheduler.capture.reveal_window(
                scheduler.capture.owner_aliases(self.cfg))
        except Exception as exc:
            ok, msg = False, str(exc)
        scheduler.record(self.cfg, "ui", action="wechat_front",
                         ok=bool(ok), detail=msg)

    def start_scheduler(self):
        # 2026-12-08 用户：只有点「启动」才重新允许把微信切回前台。
        scheduler.act.set_activation_allowed(True)
        with self.sched_lock:
            if self.sched_thread and self.sched_thread.is_alive():
                # 用户「停止→马上启动」：旧循环还没退场，撤销停止标志让它继续跑，
                # 否则会变成一个「显示运行中、其实已停」的空壳
                if self.sched_stop.is_set():
                    self.sched_stop.clear()
                    scheduler.record(self.cfg, "ui", action="scheduler", detail="恢复定时循环")
                # 秘境被应急停过时，再点一次「启动定时循环」就能带回来，
                # 不用再去找单独的秘境启动入口
                if self.mission_follows_scheduler() and not self.mission.snapshot()["running"]:
                    self._auto_start_mission()
                return True
            self.reload_cfg()  # 网页点「停止→启动」即可吃到新加的活动任务
            self.sched_stop.clear()
            # 新一轮记下当前停止 epoch：之前那次停止不会挡住这次启动
            stop_epoch = scheduler.current_stop_epoch(self.cfg)
            state = safety.State(self.cfg)
            state.data.pop("sched_error", None)
            state.save()
            self.sched_thread = threading.Thread(
                target=scheduler.run_loop,
                args=(self.cfg, state, True),
                kwargs={"tick_sec": 20, "stop_event": self.sched_stop,
                        "stop_epoch": stop_epoch,
                        "on_tick": (lambda: self._auto_start_mission(new_day_only=True))
                        if self.mission_follows_scheduler() else None},
                daemon=True,
            )
            self.sched_thread.start()
            scheduler.record(self.cfg, "ui", action="scheduler", detail="启动定时循环")
            if self.mission_follows_scheduler():
                self._auto_start_mission()
            return True

    def stop_scheduler(self):
        """停止定时循环；follow_scheduler 开启时连秘境一起停。

        2026-11-23 用户：「控制台页面的停止按钮怎么不起作用」。follow_scheduler
        下秘境是随循环自动起的，旧版停止只置调度标志、不停秘境，页面上按了停止
        微信照样被操作、日志照样刷秘境 —— 观感就是按钮坏了。现在与启动对称：
        一起起、一起停。follow_scheduler=false 时仍只停调度（旧行为）。
        「停止→立刻启动」的竞态已由 Mission.start 的退场等待解决。
        """
        # 2026-12-08 用户：停止后不要再把微信切回前台（在途的技能连发/收尾也
        # 不许抢前台）；只有点「启动」才恢复。手动执行任务仍临时放行。
        # follow_scheduler=false 时秘境还在跑，仍要抢前台，不能一起关掉。
        if self.mission_follows_scheduler() or not self.mission.snapshot().get("running"):
            scheduler.act.set_activation_allowed(False)
        # 先落磁盘广播，再置本进程 Event：其它实例/已派发的后台线程也会读到，
        # 旧版只置内存 Event，请求落到哪个进程就只停哪个进程（两端都点了没用）。
        sig = scheduler.request_global_stop(self.cfg, by="webui")
        self.sched_stop.set()
        # 点停止时兜底抬键：避免停下的瞬间正好卡在一个 down 上
        try:
            scheduler.act.release_all()
        except Exception:
            pass
        # 同步等调度线程退场（最多 2 秒）：页面刷新状态时直接看到「未运行」，
        # 不用再等一个 tick；卡在长任务里也不至于把 HTTP 拖到超时。
        th = self.sched_thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
        mission_done = None
        if self.mission_follows_scheduler():
            mission_done = self.mission.stop()
            detail = "停止定时循环并停秘境" if mission_done else \
                "停止定时循环并停秘境（秘境当前动作收尾中）"
        else:
            detail = "停止定时循环"
        scheduler.record(self.cfg, "ui", action="scheduler", detail=detail)
        return {
            "ok": True,
            "running": bool(self.sched_thread and self.sched_thread.is_alive()),
            "mission_stopped": mission_done,
            "stop_epoch": sig.get("epoch"),
            "stop_at": sig.get("at"),
        }

    def stats_report(self, ttl=2.0):
        """争霸收支 / 阵灵掉落 / 秘境收益（台账统计，纯读 jsonl）。

        页面每 1 秒轮询一次状态，这里缓存 2 秒，避免每次都重读台账；
        点「查今日收益」「应援成功」后最多 2 秒内刷新到最新数字。
        """
        now = time.time()
        memo = getattr(self, "_stats_memo", None)
        if memo and now - memo[0] < ttl:
            return memo[1]
        mult = (self.cfg.liujie or {}).get("reward_multiplier") or stats.DEFAULT_REFUND_X
        try:
            # 收益兜底：升级前只在 state.json 有当日收益，gain.jsonl 还没落盘。
            st = safety.State(self.cfg)
            state_gain = st.data.get("gain") or self.mission.data.get("gain")
            if isinstance(state_gain, dict) and str(state_gain.get("day") or "")[:10] != time.strftime("%Y-%m-%d"):
                state_gain = None      # 跨天旧快照不认，避免显示昨天的收益
            zl = stats.zhenling_stats(self.cfg.state_dir)
            # 阵灵觉醒进度单独读：阵灵进度记录任务默认关闭，没记过也要给页面
            # 一个明确的 has_data=False，别让整块统计因为进度缺失变成 error。
            try:
                zl["progress"] = stats.zhenling_progress(self.cfg.state_dir)
            except Exception:
                zl["progress"] = {"has_data": False, "day": None, "ts": None, "pieces": []}
            out = {
                "liujie": stats.liujie_stats(self.cfg.state_dir, multiplier=mult),
                "zhenling": zl,
                "gain": stats.gain_stats(self.cfg.state_dir, state_gain=state_gain),
                "wealth_hourly": stats.wealth_hourly_stats(self.cfg.state_dir),
                "goldshop": stats.goldshop_stats(self.cfg.state_dir),
            }
        except Exception as exc:      # 台账坏了也不能让整个状态接口 500
            out = {"error": str(exc)}
        self._stats_memo = (now, out)
        return out

    def status(self):
        state = safety.State(self.cfg)
        winner = scheduler.liujie_last_winner(state, self.cfg)
        return {
            "mission": self.mission.snapshot(),
            "boot_id": BOOT_ID,
            "scheduler": {
                "running": bool(self.sched_thread and self.sched_thread.is_alive()),
                "error": state.data.get("sched_error"),
            },
            "sent_today": state.sent_today(),
            # 总览卡片：最近一场榜单榜首（下一场应援会排除它）
            "liujie_exclude": scheduler.FACTION_FULL.get(winner) if winner else None,
            "stats": self.stats_report(),
            "target": self.get_target(),
        }

    def set_task_cfg(self, name, patch):
        state = safety.State(self.cfg)
        if not any(t["name"] == name for t in self.cfg.tasks):
            return None
        state.set_task_cfg(name, patch)
        scheduler.record(self.cfg, "ui", action="cfg",
                         detail="修改任务配置 %s：%s" % (name, json.dumps(patch, ensure_ascii=False)))
        return patch

    def get_auto_update(self):
        """总览页「软件自动更新」卡片：完整计划 + 本机是否支持系统任务。"""
        schedule = auto_update_schedule(self.cfg)
        out = {
            "default": AUTO_UPDATE_DEFAULT,
            "task": AUTO_UPDATE_TASK,
            "supported": os.name == "nt",
            "override": os.path.exists(
                os.path.join(self.cfg.state_dir, AUTO_UPDATE_SCHEDULE_FILE)),
        }
        out.update(schedule)
        out["schedule"] = schedule
        out["log"] = auto_update_runs(self.cfg)
        return out

    def set_auto_update(self, value):
        """保存完整计划，并立即重建、查询验证 Windows 计划任务。"""
        if isinstance(value, dict) and isinstance(value.get("schedule"), dict):
            raw = value["schedule"]
        elif isinstance(value, dict):
            raw = auto_update_schedule(self.cfg)
            raw.update(value)
        else:
            raw = auto_update_schedule(self.cfg)
            raw["time"] = value
        try:
            schedule = save_auto_update_schedule(self.cfg, raw)
        except ValueError as exc:
            return {"ok": False, "why": str(exc)}
        applied = apply_auto_update_schedule(self.cfg, schedule)
        scheduler.record(
            self.cfg, "ui", action="auto_update",
            detail="软件自动更新计划改为 %s%s" % (
                json.dumps(schedule, ensure_ascii=False),
                "" if applied["applied"] else "（系统任务未更新：%s）" % applied["why"]))
        return {"ok": True, "schedule": schedule, "time": schedule["time"],
                "frequency": schedule["frequency"],
                "applied": bool(applied["applied"]), "why": applied["why"],
                "detail": applied.get("detail", "")}

    def set_zhenhun_cfg(self, targets=None, mode=None):
        """秘境页「挑战镇魂」：改打法/清单，立刻对运行中的秘境生效。

        targets=[] 或 mode="" 表示撤销该项覆盖，回退 config.yaml；
        非法编号/未知打法返回 ok=false + why，前端直接提示，不写坏状态。
        """
        try:
            out = self.mission.set_zhenhun_cfg(targets=targets, mode=mode)
        except ValueError as exc:
            return {"ok": False, "why": str(exc)}
        scheduler.record(self.cfg, "ui", action="mission_cfg",
                         detail="修改挑战镇魂：%s" % json.dumps(out, ensure_ascii=False))
        return dict(out, ok=True)

    def set_reply_cfg(self, mentions=None):
        """秘境页「回复识别」：改「只认 @ 我的哪些称呼」，立刻对运行中的秘境生效。

        mentions 为空 = 撤销控制台覆盖、回退 config.yaml 的 mission.reply_mentions；
        非法值返回 ok=false + why，前端直接提示，不写坏状态。
        """
        try:
            out = self.mission.set_reply_cfg(mentions)
        except ValueError as exc:
            return {"ok": False, "why": str(exc)}
        scheduler.record(self.cfg, "ui", action="mission_cfg",
                         detail="修改回复识别称呼：%s" % json.dumps(out, ensure_ascii=False))
        return dict(out, ok=True)

    def set_liujie_strategy(self, strategy=None):
        """争霸页「押注策略」：auto 按近期胜率择优 / follow / avoid / off / predict。

        空值 = 撤销控制台覆盖，回退 config.yaml 的 liujie.strategy；下一场应援立即生效
        （每次预测都会重读 state，不用重启）。非法值返回 ok=false + why。
        """
        state = safety.State(self.cfg)
        val = str(strategy or "").strip().lower()
        if val and val not in scheduler.LIUJIE_STRATEGIES:
            return {"ok": False, "why": "未知策略 %s（可选 race / adaptive / auto / follow / avoid / off / predict）" % strategy}
        if val:
            state.data["liujie_strategy"] = val
        else:
            state.data.pop("liujie_strategy", None)
        state.save()
        out = {"strategy": scheduler.liujie_strategy(self.cfg, state),
               "override": bool(val)}
        scheduler.record(self.cfg, "ui", action="liujie_strategy",
                         detail="押注策略 → %s" % out["strategy"])
        return dict(out, ok=True)

    def force_set_counter(self, body=None):
        """总览页「强制改台账数字」：把某微信号某任务的当日次数直接写成指定值。

        2026-12-18 用户：重启后次数台账没更新，需要一个按钮手动改数字，不用
        等任务再跑一轮。authoritative=True 允许把虚高次数改小（和游戏回执校准
        同款），只写本机 .wxmacro/task_counter.jsonl，不碰 config.yaml。
        """
        db = getattr(scheduler, "ledgerdb", None)
        if db is None:
            return {"ok": False, "why": "台账模块未加载"}
        body = body or {}
        task = str(body.get("task") or "").strip()
        if not task:
            return {"ok": False, "why": "没选任务"}
        try:
            value = max(0, int(str(body.get("value")).strip()))
        except (TypeError, ValueError):
            return {"ok": False, "why": "次数要填整数"}
        cap = body.get("cap")
        try:
            cap = None if cap in (None, "") else max(0, int(str(cap).strip()))
        except (TypeError, ValueError):
            return {"ok": False, "why": "上限要填整数或留空"}
        who = str(body.get("instance") or "").strip() or None
        ok = db.set_counter(self.cfg, task, value, cap=cap, instance=who,
                            authoritative=True)
        if not ok:
            return {"ok": False, "why": "写本机台账失败（看 mission.log）"}
        name = who or db.instance_name(self.cfg)
        scheduler.record(self.cfg, "ui", action="counter_force_set",
                         detail="强制改台账 %s %s=%d%s"
                                % (name, task, value,
                                   "" if cap is None else " / %d" % cap))
        return {"ok": True, "instance": name, "task": task,
                "value": value, "cap": cap}

    def read_gain(self):
        """秘境页「查今日收益」：让秘境线程发一次「今日秘境收益」。

        发送要走微信窗口和 SEND_LOCK，必须交给秘境自己的线程/实例，
        不能在请求线程里直接发（会和定时循环/秘境推进抢窗口）。
        """
        return self._mission_query(self.mission.read_gain_now, "今日秘境收益")

    def read_zhenling(self):
        """统计页「发送装备查进度」：后台线程发一次「装备」并写入进度快照。

        2026-12-19 用户：阵灵觉醒进度发「装备」就能获得到，不必等任务定时跑。
        发送要走微信窗口和 SEND_LOCK，放后台线程避免卡住 HTTP 请求。
        """
        def _run():
            try:
                with scheduler.act.activation_allowed_for_action():
                    out = scheduler.query_zhenling_progress(self.cfg, reason="manual-web")
            except Exception as exc:
                scheduler.record(self.cfg, "ui", action="zhenling_progress",
                                 detail="查阵灵觉醒进度失败：%s" % exc)
                return
            scheduler.record(self.cfg, "ui", action="zhenling_progress",
                             detail="查阵灵觉醒进度：" +
                                    ("成功" if out.get("ok") else (out.get("why") or "失败")))
        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "started": True, "cmd": "装备"}

    def read_today(self):
        """秘境页「查今日探索」：按当前界发「今日秘境X」，重读探索程度。

        指令不是固定的「今日秘境神界」，在哪一界就发哪一界（2026-11-25）。
        提示也回实际发出的那条，别再显示占位符 X。
        """
        return self._mission_query(self.mission.read_today_now,
                                   "今日秘境#%s" % self.mission.current_realm())

    def _mission_query(self, fn, label):
        if not self.mission.snapshot().get("running"):
            return {"ok": False, "why": "秘境没在跑（发送要落在秘境线程），先点「重启秘境」"}

        def _run():
            # 手动查询是用户明确点的：临时放行抢前台，查完恢复停止后的开关
            with scheduler.act.activation_allowed_for_action():
                fn()

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "started": True, "cmd": label}

    def run_task(self, name, execute):
        state = safety.State(self.cfg)
        task = scheduler.find_effective(self.cfg, state, name)
        if task is None:
            return None
        # 手动执行单个任务是用户明确点的：临时放行抢前台（自动任务停止后仍不抢）
        with scheduler.act.activation_allowed_for_action():
            out = scheduler.execute_task(self.cfg, state, task, execute, reason="manual-web")
        scheduler.record(self.cfg, "ui", action="run",
                         detail="手动执行 %s：%s" % (name, out.get("status")))
        return out

    # ---- 目标群白名单：网页可改，写进 .wxmacro 覆盖文件 ----
    def get_target(self):
        state = safety.State(self.cfg)
        override = safety.read_target_override(self.cfg)
        rt = scheduler._GROUP_STATE
        return {"title_contains": state.get_target_contains(self.cfg),
                "candidates": safety.target_candidates(self.cfg),
                "default": safety.default_target(self.cfg),
                "auto_switch": safety.auto_switch_enabled(self.cfg),
                "override_default": override["default"],
                "override_auto_switch": override["auto_switch"],
                # 群连续 180 秒无回复就换下一个群：面板上直接把运行时
                # 状态显示出来，省得翻台账才知道「现在到底在哪个群」。
                "runtime": {"group": rt.get("name") or "",
                            "silent_sec": int(time.time() - float(rt.get("silent_since") or 0))
                                          if rt.get("silent_since") else 0,
                            "limit_sec": scheduler.group_silent_sec(self.cfg),
                            "last_switch_at": float(rt.get("last_switch_at") or 0),
                            "last_switch_to": rt.get("last_to") or ""},
                "source": "web" if os.path.exists(
                    os.path.join(self.cfg.state_dir, safety.TARGET_OVERRIDE_FILE)) else "config"}

    def set_target(self, needles, default=None, auto_switch=None):
        state = safety.State(self.cfg)
        try:
            payload = state.set_target_settings(needles, default, auto_switch)
        except safety.GuardError as exc:
            return {"ok": False, "why": str(exc)}
        detail = "修改目标群：%s" % "、".join(payload["title_contains"])
        if payload.get("default"):
            detail += "；默认群 %s" % payload["default"]
        detail += "；自动切群" + ("开" if payload.get("auto_switch", True) else "关")
        scheduler.record(self.cfg, "ui", action="target", detail=detail)
        return {"ok": True, **payload,
                "candidates": safety.target_candidates(self.cfg),
                "auto_switch": safety.auto_switch_enabled(self.cfg)}


def make_handler(control):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _write(self, body):
            # 浏览器关标签/刷新会断开连接，Broken pipe 是噪音不是故障
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._write(body)

        def _page(self):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # 2026-11-23：禁止浏览器缓存首页，确保主题/布局改动刷新即生效
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self._write(body)

        def _asset(self, name):
            """提供 tab 立绘等静态资源。仅允许 assets 目录内的白名单文件，防目录穿越。"""
            allowed = {"overview.png", "logs.png", "liujie.png", "mission.png"}
            if name not in allowed:
                self.send_response(404)
                self.end_headers()
                return
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "assets", name)
            try:
                with open(path, "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self._write(body)

        def _body_json(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except Exception:
                return {}

        def do_GET(self):
            if self.path == "/api/status":
                self._json(control.status())
            elif self.path == "/api/tasks":
                state = safety.State(control.cfg)
                self._json({"tasks": task_rows(control.cfg, state)})
            elif self.path == "/api/logs":
                self._json({"logs": _tail_logs(control.cfg)})
            elif self.path == "/api/target":
                self._json(control.get_target())
            elif self.path == "/api/update":
                self._json(control.get_auto_update())
            elif self.path == "/api/liujie/rounds":
                self._json(liujie_rounds_payload(control.cfg))
            elif self.path.startswith("/api/counters"):
                self._json(counters_payload(control.cfg))
            elif self.path.startswith("/api/tasknotes"):
                self._json(tasknotes_payload(control.cfg))
            elif self.path in ("/", "/index.html"):
                self._page()
            elif self.path.startswith("/assets/"):
                self._asset(self.path[len("/assets/"):])
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            routes = {
                "/api/mission/start": control.start_mission,
                "/api/mission/stop": control.stop_mission,
                "/api/mission/reset_today": control.reset_mission_today,
                "/api/scheduler/start": control.start_scheduler,
                "/api/scheduler/stop": control.stop_scheduler,
            }
            parts = [p for p in self.path.split("/") if p]
            if self.path in routes:
                out = routes[self.path]()
                # 2026-12-08 用户：只有点「启动」才把微信切回前台；点「停止」后
                # 在途的连发/收尾也不再抢前台（act.activation_allowed 闸门）。
                if self.path in ("/api/scheduler/start", "/api/mission/start") and out:
                    control._bring_wechat_front()
                # 停止类接口返回 {ok, running, mission_stopped}：页面据 running
                # 判断是否真的停了（旧版只回 ok，前端看不到真实状态）
                payload = {"ok": bool(out)}
                if isinstance(out, dict):
                    payload.update(out)
                    payload["ok"] = out.get("ok", True)
                self._json(payload)
                return
            if self.path == "/api/target":
                body = self._body_json()
                self._json(control.set_target(body.get("title_contains"),
                                              body.get("default"),
                                              body.get("auto_switch")))
                return
            if self.path == "/api/update":
                self._json(control.set_auto_update(self._body_json()))
                return
            if self.path == "/api/mission/zhenhun":
                body = self._body_json()
                self._json(control.set_zhenhun_cfg(body.get("targets"),
                                                   body.get("mode")))
                return
            if self.path == "/api/mission/reply":
                body = self._body_json()
                self._json(control.set_reply_cfg(body.get("mentions")))
                return
            if self.path == "/api/liujie/strategy":
                body = self._body_json()
                self._json(control.set_liujie_strategy(body.get("strategy")))
                return
            if self.path == "/api/mission/gain":
                self._json(control.read_gain())
                return
            if self.path == "/api/mission/zhenling":
                self._json(control.read_zhenling())
                return
            if self.path == "/api/mission/today":
                self._json(control.read_today())
                return
            if self.path == "/api/counters/set":
                self._json(control.force_set_counter(self._body_json()))
                return
            # /api/tasks/<name>/cfg 与 /api/tasks/<name>/run
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks":
                name, action = parts[2], parts[3]
                body = self._body_json()
                if action == "cfg":
                    patch = {}
                    if body.get("enabled") is not None:
                        patch["enabled"] = bool(body["enabled"])
                    # at / slots 用 null 表示「撤销覆盖，回退 config.yaml」
                    if "at" in body:
                        if body["at"] is None:
                            patch["at"] = None
                        else:
                            cleaned_at = clean_at(body["at"])
                            if not cleaned_at:
                                self.send_response(400)
                                self.end_headers()
                                return
                            patch["at"] = cleaned_at
                    if "slots" in body:
                        slots = body["slots"]
                        if slots:
                            cleaned = clean_slots(slots)
                            if not cleaned:
                                self.send_response(400)
                                self.end_headers()
                                return
                            patch["slots"] = cleaned
                        else:
                            patch["slots"] = None  # 清空覆盖，回退 config
                    # 一键觉醒阵灵：序号 + 数量/保留量/进度阈值；null=撤销覆盖
                    if "awaken_slots" in body:
                        raw = body["awaken_slots"]
                        patch["awaken_slots"] = clean_slots(raw) if raw else None
                    if "strengthen_slots" in body:
                        raw = body["strengthen_slots"]
                        if raw:
                            cleaned = clean_slots(raw, 14)
                            if not cleaned:
                                self.send_response(400)
                                self.end_headers()
                                return
                            patch["strengthen_slots"] = cleaned
                        else:
                            patch["strengthen_slots"] = None
                    if "equip_slots" in body:
                        raw = body["equip_slots"]
                        if raw:
                            cleaned = clean_equip_slots(raw)
                            if not cleaned:
                                self.send_response(400)
                                self.end_headers()
                                return
                            patch["equip_slots"] = cleaned
                        else:
                            patch["equip_slots"] = None
                    for key, lo, hi in (("awaken_count", 1, 999),
                                        ("awaken_min_stock", 0, 9999),
                                        ("awaken_max_progress", 0, 100)):
                        if key not in body:
                            continue
                        raw = body[key]
                        if raw is None:
                            patch[key] = None
                            continue
                        try:
                            val = int(raw)
                        except (TypeError, ValueError):
                            self.send_response(400)
                            self.end_headers()
                            return
                        if not lo <= val <= hi:
                            self.send_response(400)
                            self.end_headers()
                            return
                        patch[key] = val
                    # 灵植园（2026-12-15）：种什么/几阶/购买开关与数量/每轮种几块；
                    # null=撤销覆盖，回退 config.yaml
                    if "plant" in body:
                        val = body["plant"]
                        if val is None:
                            patch["plant"] = None
                        elif str(val) in scheduler.GARDEN_PLANT_SEQ:
                            patch["plant"] = str(val)
                        else:
                            self.send_response(400)
                            self.end_headers()
                            return
                    if "tier" in body:
                        val = body["tier"]
                        if val is None:
                            patch["tier"] = None
                        else:
                            try:
                                iv = int(val)
                            except (TypeError, ValueError):
                                self.send_response(400)
                                self.end_headers()
                                return
                            if not 1 <= iv <= 9:
                                self.send_response(400)
                                self.end_headers()
                                return
                            patch["tier"] = iv
                    if "seed_buy" in body:
                        patch["seed_buy"] = None if body["seed_buy"] is None else bool(body["seed_buy"])
                    for key, lo, hi in (("seed_qty", 0, 999), ("plant_lands", 0, 24)):
                        if key not in body:
                            continue
                        raw = body[key]
                        if raw is None:
                            patch[key] = None
                            continue
                        try:
                            val = int(raw)
                        except (TypeError, ValueError):
                            self.send_response(400)
                            self.end_headers()
                            return
                        if not lo <= val <= hi:
                            self.send_response(400)
                            self.end_headers()
                            return
                        patch[key] = val
                    out = control.set_task_cfg(name, patch)
                    if out is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self._json({"ok": True, "patch": patch})
                    return
                if action == "run":
                    out = control.run_task(name, bool(body.get("execute")))
                    if out is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self._json({"ok": out.get("status", "").startswith("sent") or out.get("status") == "dry-run", **out})
                    return
            self.send_response(404)
            self.end_headers()

    return Handler


def serve(cfg, port=8765, open_browser=True):
    control = Control(cfg)
    httpd = None
    for p in range(port, port + 20):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", p), make_handler(control))
            break
        except OSError:
            continue
    if httpd is None:
        raise SystemExit("端口 %d~%d 全部被占用" % (port, port + 19))
    actual = httpd.server_address[1]
    url = "http://127.0.0.1:%d/" % actual
    write_port_file(cfg, actual)
    print("黑神话控制台：%s （Ctrl+C 退出）" % url, flush=True)
    # 2026-11-23 用户：服务一启动就自动拉起定时循环（秘境随 follow_scheduler 带起），
    # 不再依赖启动脚本那句 curl / IDE 里手动点网页按钮。默认关闭；两端 config.yaml
    # 显式开 webui.autostart_scheduler: true。精简测试配置没有此段 → 不误起线程。
    # start_scheduler 幂等，脚本随后那句 POST /api/scheduler/start 重复调用也安全。
    if (cfg.raw.get("webui") or {}).get("autostart_scheduler", False) is True:
        def _autostart():
            try:
                control.start_scheduler()
            except Exception as exc:
                scheduler.record(cfg, "ui", action="scheduler_autostart_failed", detail=str(exc))
        threading.Thread(target=_autostart, name="scheduler-autostart", daemon=True).start()
    if open_browser:
        # 等 serve_forever 进入 accept 循环再打开，页面里的 fetch 才不用排队干等
        opener = threading.Timer(0.3, open_console, args=(url,))
        opener.daemon = True
        opener.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        # 控制台退出时兜底抬键：万一正好卡在某个 down 上，别把鼠标留在按下态
        try:
            scheduler.act.release_all()
        except Exception:
            pass
        httpd.server_close()
        remove_port_file(cfg, actual)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="wxmacro-webui", description="黑神话网页控制台")
    ap.add_argument("-c", "--config", default=os.path.join(os.getcwd(), "config.yaml"))
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args(argv)
    cfg = Config.load(os.path.abspath(args.config))
    return serve(cfg, port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
