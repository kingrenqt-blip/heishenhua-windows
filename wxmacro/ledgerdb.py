"""任务次数 / 任务心跳 / 争霸状态的本地台账（2026-12-13 起不再连数据库）。

历史：2026-11-26 曾把主机+两台虚拟机的争霸档位、已结算榜单、当日押注、
任务次数写进 PostgreSQL ``game`` 库。2026-12-13 用户明确「不用共享数据了，
只读本地」，于是整段数据库连接与 SQL 逻辑删除，所有读写都落在 ``.wxmacro``
目录下的文本文件：

- ``task_counter.jsonl``  各微信号 × 任务的当日次数（控制台「今日次数」）
- ``task_notes.jsonl``    任务结论心跳（每轮 status/why，控制台排障用）
- ``liujie_state.json``   争霸押注档位（单机）
- ``liujie_board.json``   已结算榜单去重（单机）
- ``liujie_bets.json``    当日押注（单机）

写入一律追加/合并文本，控制台直接读，不依赖任何外部服务。
"""

import hashlib
import json
import os
import re
import socket
import sys
import threading
from datetime import datetime

_LOCK = threading.RLock()

COUNTER_FILE = "task_counter.jsonl"
COUNTER_SNAPSHOT_FILE = "task_counter_today.jsonl"   # 随日志上传的当日次数快照（别的机器读）
UPLOAD_DIR = "log-upload"                            # 日志上传仓库的本地克隆目录
TASK_NOTE_FILE = "task_notes.jsonl"
LIUJIE_STATE_FILE = "liujie_state.json"
LIUJIE_BOARD_FILE = "liujie_board.json"
LIUJIE_BET_FILE = "liujie_bets.json"

LIUJIE_TIER_KEY = "liujie_tier"


def _state_dir(cfg):
    base = getattr(cfg, "state_dir", "") or ""
    if not base:
        base = os.path.join(os.getcwd(), ".wxmacro")
    return base


def _path(cfg, name):
    return os.path.join(_state_dir(cfg), name)


def instance_name(cfg):
    """本机实例名：环境变量 > config.instance > instance.txt > 主机名。

    同机双开时第二个号在 config2.yaml 里写 ``instance: mac2``，两份本机台账
    （次数/押注）才不会被当成同一台机器。
    """
    env = (os.environ.get("WXMACRO_INSTANCE") or "").strip()
    if env:
        return env
    conf = str(getattr(cfg, "instance", "") or "").strip()
    if conf:
        return conf
    path = _path(cfg, "instance.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            name = fh.read().strip()
    except OSError:
        name = ""
    return name or socket.gethostname()


def _canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def row_key(ledger, row):
    """内容指纹：同一台账同一 ts 同一内容只记一次（重复推送/重放幂等）。"""
    body = _canon(row)
    return hashlib.sha1(("%s|%s" % (ledger, body)).encode("utf-8")).hexdigest()


def _day_of(ts_text):
    head = str(ts_text or "")[:10]
    try:
        datetime.strptime(head, "%Y-%m-%d")
        return head
    except ValueError:
        return datetime.now().strftime("%Y-%m-%d")


def _read_jsonl(path):
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
        return []
    return rows


def _append_jsonl(path, row):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def _compact_jsonl(path, keep_max=True, limit_bytes=262144):
    """文件超过 256KB 时按「同 ts+内容」去重合并重写，避免无限膨胀。"""
    try:
        if os.path.getsize(path) < limit_bytes:
            return
    except OSError:
        return
    seen = {}
    for item in _read_jsonl(path):
        key = _canon(item)
        cur = seen.get(key)
        if cur is None:
            seen[key] = item
        elif keep_max and int(item.get("value") or 0) > int(cur.get("value") or 0):
            seen[key] = item
    try:
        with open(path, "w", encoding="utf-8") as fh:
            for item in seen.values():
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _compact_counter_jsonl(path, limit_bytes=262144):
    """次数台账超过 256KB 时按 (day, instance, task) 合并，只保留 updated_at
    最新的一条。旧版按整行内容去重，而每行 updated_at 都不同，历史行永远合不掉，
    文件膨胀后每次 set_counter 都全量重写，拖慢整个调度循环。"""
    try:
        if os.path.getsize(path) < limit_bytes:
            return
    except OSError:
        return
    latest = {}
    order = []
    for item in _read_jsonl(path):
        key = (str(item.get("day") or ""), _norm_instance(item.get("instance")),
               str(item.get("task") or ""))
        cur = latest.get(key)
        if cur is None:
            latest[key] = item
            order.append(key)
        elif str(item.get("updated_at") or "") >= str(cur.get("updated_at") or ""):
            latest[key] = item
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for key in order:
                fh.write(json.dumps(latest[key], ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ 兼容层

def available(cfg):
    """始终 False：已无共享数据库，调用方一律走本地分支。"""
    return False


def last_error():
    return ""


# ------------------------------------------------------------------ 专项台账

def append(cfg, ledger, row, instance=None):
    """写一条专项台账。本地 jsonl 已由 record_ledger 写盘，这里只补任务心跳。"""
    if not isinstance(row, dict):
        return False
    if ledger != "task":
        return False
    ts_text = str(row.get("ts") or datetime.now().isoformat(timespec="seconds"))
    item = dict(row)
    item["ts"] = ts_text
    item["instance"] = instance or instance_name(cfg)
    with _LOCK:
        ok = _append_jsonl(_path(cfg, TASK_NOTE_FILE), item)
        _compact_jsonl(_path(cfg, TASK_NOTE_FILE), keep_max=False)
    return ok


def fetch(cfg, ledger, day=None, event=None, limit=2000):
    """读台账事件（旧→新）。本地 jsonl 由 scheduler 自行合并，这里只回任务心跳。"""
    if ledger != "task":
        return []
    rows = _read_jsonl(_path(cfg, TASK_NOTE_FILE))
    if day:
        rows = [r for r in rows if _day_of(r.get("ts")) == day]
    if event:
        rows = [r for r in rows if str(r.get("event") or "") == event]
    return rows[-max(1, int(limit)):]


def recent_tasks(cfg, limit=60):
    """最近的任务心跳：``[{instance, task, status, why, ts}]``（新→旧）。"""
    limit = max(1, min(int(limit or 60), 300))
    rows = _read_jsonl(_path(cfg, TASK_NOTE_FILE))
    out = [{
        "instance": r.get("instance") or "",
        "task": r.get("task") or "",
        "status": r.get("status") or "",
        "why": r.get("why") or "",
        "ts": r.get("ts") or "",
    } for r in rows]
    out.reverse()
    return out[:limit]


# ------------------------------------------------------------------ 争霸状态

def liujie_tier(cfg):
    """本地争霸档位 {tier, at, by}；没写过返回 None。"""
    data = _read_json(_path(cfg, LIUJIE_STATE_FILE), {})
    val = data.get(LIUJIE_TIER_KEY) if isinstance(data, dict) else None
    if not isinstance(val, dict):
        return None
    try:
        out = dict(val)
        out["tier"] = int(out.get("tier"))
        return out
    except (TypeError, ValueError):
        return None


def liujie_set_tier(cfg, tier, at=None, by=None, only_if_newer=True):
    """写本地档位；only_if_newer=True 时只在 at 更新（LWW）时覆盖。"""
    tier = max(0, int(tier))
    at = at or datetime.now().isoformat(timespec="seconds")
    who = by or instance_name(cfg)
    with _LOCK:
        data = _read_json(_path(cfg, LIUJIE_STATE_FILE), {})
        cur = data.get(LIUJIE_TIER_KEY) if isinstance(data, dict) else None
        if only_if_newer and isinstance(cur, dict) and str(cur.get("at") or "") > at:
            return False
        data = dict(data) if isinstance(data, dict) else {}
        data[LIUJIE_TIER_KEY] = {"tier": tier, "at": at, "by": who}
        return _write_json(_path(cfg, LIUJIE_STATE_FILE), data)


def liujie_settle(cfg, day, sig, scored, next_tier, faction="", winner=""):
    """原子结算一张榜单（本地去重）。

    返回 {"claimed": bool, "tier": int|None}；claimed=False 表示这张榜本机
    已经结算过，不再升降档。
    """
    who = instance_name(cfg)
    key = "%s|%s" % (day, sig)
    with _LOCK:
        boards = _read_json(_path(cfg, LIUJIE_BOARD_FILE), {})
        boards = dict(boards) if isinstance(boards, dict) else {}
        claimed = key not in boards
        cur_tier = None
        got = liujie_tier(cfg)
        if got:
            cur_tier = got.get("tier")
        new_tier = cur_tier
        if claimed:
            try:
                new_tier = int(next_tier(cur_tier))
            except Exception:
                new_tier = cur_tier
            if new_tier is not None:
                liujie_set_tier(cfg, new_tier)
        boards[key] = {
            "day": day, "sig": sig, "scored": scored, "faction": faction,
            "winner": winner, "claimed_by": who, "tier_after": new_tier,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        _write_json(_path(cfg, LIUJIE_BOARD_FILE), boards)
    return {"claimed": claimed, "tier": new_tier if claimed else cur_tier}


def liujie_record_bet(cfg, day, slot, faction, amount, instance=None):
    """记一笔当日押注（同实例同 slot 覆盖，不重复累加）。"""
    who = instance or instance_name(cfg)
    key = "%s|%s" % (slot or "", who)
    with _LOCK:
        data = _read_json(_path(cfg, LIUJIE_BET_FILE), {})
        data = dict(data) if isinstance(data, dict) else {}
        day_rows = dict(data.get(day) or {})
        day_rows[key] = {
            "slot": str(slot or ""), "faction": faction,
            "amount": int(amount or 0), "instance": who,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        data[day] = day_rows
        return _write_json(_path(cfg, LIUJIE_BET_FILE), data)


def liujie_bets(cfg, day, exclude_instance=None):
    """读当日押注：``[{side, slot, faction, amount, at}]``（旧→新）。"""
    data = _read_json(_path(cfg, LIUJIE_BET_FILE), {})
    rows = list((data.get(day) or {}).values()) if isinstance(data, dict) else []
    out = []
    for item in rows:
        who = item.get("instance") or ""
        if exclude_instance and who == exclude_instance:
            continue
        out.append({
            "side": who,
            "slot": item.get("slot") or "",
            "faction": item.get("faction") or "",
            "amount": int(item.get("amount") or 0),
            "at": item.get("at") or "",
        })
    out.sort(key=lambda r: r["at"])
    return out


# ------------------------------------------------------------------ 任务次数

def _norm_instance(value):
    """次数台账里的微信号名规范化：旧配置把同号多个群昵称连写成「飞龙在天2@飞龙在天」，
    取第一段，避免同一个微信号在控制台显示成多行。"""
    s = str(value or "").strip().lstrip("@＠")
    if "@" in s or "＠" in s:
        s = re.split(r"[@＠]", s)[0].strip()
    return s


def _counter_rows(cfg, day=None, task=None):
    rows = _read_jsonl(_path(cfg, COUNTER_FILE))
    merged = {}
    for item in rows:
        if day and item.get("day") != day:
            continue
        if task and item.get("task") != task:
            continue
        inst = _norm_instance(item.get("instance"))
        key = (inst, item.get("task") or "")
        cur = merged.get(key)
        if cur is None:
            row = dict(item)
            row["instance"] = inst
            merged[key] = row
            continue
        # 文件按时间追加，读取以最后一次写入为准；默认写入仍会取 max 防回退，
        # 只有游戏回执的 authoritative 校准允许把虚高次数改小。
        if str(item.get("updated_at") or "") >= str(cur.get("updated_at") or ""):
            cur["value"] = int(item.get("value") or 0)
            if item.get("cap") is not None:
                cur["cap"] = item.get("cap")
            cur["updated_at"] = item.get("updated_at")
    return list(merged.values())


def set_counter(cfg, task, value, cap=None, day=None, instance=None, authoritative=False):
    """写当日次数；默认取大，游戏回执 authoritative 校准时允许向下修正。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    who = instance or instance_name(cfg)
    value = max(0, int(value or 0))
    cap = None if cap in (None, "") else max(0, int(cap))
    with _LOCK:
        prev = _counter_rows(cfg, day, task)
        cur = next((r for r in prev if r.get("instance") == who), None)
        if cur is not None:
            if not authoritative:
                value = max(value, int(cur.get("value") or 0))
            if cap is None and cur.get("cap") is not None:
                cap = int(cur["cap"])
        ok = _append_jsonl(_path(cfg, COUNTER_FILE), {
            "day": day, "instance": who, "task": task,
            "value": value, "cap": cap,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        })
        _compact_counter_jsonl(_path(cfg, COUNTER_FILE))
    return ok


def _uploaded_counter_rows(cfg, day=None, task=None):
    """各机器随日志上传的当日次数快照（``log-upload/<微信号>/task_counter_today.jsonl``）。"""
    root = os.path.join(_state_dir(cfg), UPLOAD_DIR)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    rows = []
    for name in names:
        for item in _read_jsonl(os.path.join(root, name, COUNTER_SNAPSHOT_FILE)):
            if day and item.get("day") != day:
                continue
            if task and item.get("task") != task:
                continue
            row = dict(item)
            row["instance"] = _norm_instance(row.get("instance"))
            rows.append(row)
    return rows


def _merge_uploaded(local, uploaded):
    """按 (instance, task) 合并本机与上传快照，updated_at 较新的胜出。"""
    merged = {(r.get("instance") or "", r.get("task") or ""): dict(r) for r in local}
    for item in uploaded:
        key = (item.get("instance") or "", item.get("task") or "")
        cur = merged.get(key)
        if cur is None or str(item.get("updated_at") or "") > str(cur.get("updated_at") or ""):
            merged[key] = dict(item)
    return list(merged.values())


def counters(cfg, day=None, task=None, with_upload=False):
    """读某天（默认今天）各实例的任务次数：
    ``[{instance, task, value, cap, updated_at}]``。

    ``with_upload=True`` 时再把各机器随日志上传的当日快照并进来（控制台用）：
    同一 (instance, task) 取 updated_at 更新的一行。
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    rows = _counter_rows(cfg, day, task)
    if with_upload:
        rows = _merge_uploaded(rows, _uploaded_counter_rows(cfg, day, task))
    out = []
    for row in rows:
        cap = row.get("cap")
        out.append({
            "instance": row.get("instance") or "",
            "task": row.get("task") or "",
            "value": int(row.get("value") or 0),
            "cap": (int(cap) if cap is not None else None),
            "updated_at": row.get("updated_at") or "",
        })
    return sorted(out, key=lambda r: (r["task"], r["instance"]))


def stats(cfg):
    """自检用：各本地台账条数。"""
    counters_rows = _read_jsonl(_path(cfg, COUNTER_FILE))
    return {
        "db": "local:%s" % _state_dir(cfg),
        "instance": instance_name(cfg),
        "ledgers": {"task": len(_read_jsonl(_path(cfg, TASK_NOTE_FILE)))},
        "counters": len(counters_rows),
        "liujie_boards": len(_read_json(_path(cfg, LIUJIE_BOARD_FILE), {})),
        "liujie_tier": liujie_tier(cfg),
    }


def main(argv=None):
    import argparse
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from wxmacro import config as config_mod

    ap = argparse.ArgumentParser(description="本地台账自检（2026-12-13 起不再连数据库）")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--check", action="store_true", help="打印本地台账条数")
    args = ap.parse_args(argv)

    cfg = config_mod.Config.load(args.config)
    info = stats(cfg)
    print("实例: %s   台账目录: %s" % (info["instance"], _state_dir(cfg)))
    print("任务心跳: %d 条   次数记录: %d 条   已结算榜单: %d 张"
          % (info["ledgers"]["task"], info["counters"], info["liujie_boards"]))
    print("争霸档位: %s" % json.dumps(info["liujie_tier"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
