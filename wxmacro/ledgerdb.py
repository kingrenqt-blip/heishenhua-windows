"""共享台账（PostgreSQL）：主机 + 虚拟机多任务共用一份争霸数据。

为什么改数据库（2026-11-26 用户）：
    原先主机与虚拟机之间靠 VMware 共享目录里的 ``liujie_peer*.json`` 互通，
    共享目录没挂上（或路径变了）就整段失效；三台实例各写各的 ``state.json``，
    押注档位、已结算榜单、当日押注互不可见，同一天容易重复押同一阵营、
    档位阶梯被另一台的旧值覆盖。改成 PG 之后：
      - ``ledger_event``：专项台账（liujie/wealth/progress/zhaixing/hehuan…）
        统一入库，主机控制台能直接看到 VM 写的每一笔；
      - ``shared_state``：争霸档位这类「全局唯一」状态，带时间戳 LWW 合并；
      - ``liujie_board``：同一天同一张榜单只允许结算一次（主键去重），
        三台实例同时判榜也只升/降一次档；
      - ``liujie_bet``：各实例当日押注，主机据此避开 VM 押过的阵营。

设计约束（很重要）：
    数据库只是「共享层」，不是硬依赖。没装驱动 / 连不上 / 配置关掉时，
    这里所有函数都安静降级（返回 False / None / []），本地 jsonl 照旧写，
    发送与判榜流程不受任何影响。连接按线程缓存，``connect_timeout`` 默认
    3 秒，失败后 30 秒内不再重试，避免拖慢二十秒一轮的调度循环。

建库（主机执行一次）::

    createdb -U postgres game          # 或 CREATE DATABASE game;
    psql -U postgres -d game -f sql/game_ledger.sql   # 表也会由本模块自动建

自检::

    python -m wxmacro.ledgerdb --check
"""

import hashlib
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime

_DEFAULT_CONF = {
    "enabled": False,
    "host": "127.0.0.1",
    "port": 5432,
    "dbname": "game",
    "user": "postgres",
    # 本机 postgres 的既有密码（MES/ircm 那套一直在用），别再改成 postgres，
    # 改了会把你其它项目连不上（2026-11-26 踩过）。
    "password": "oneg123456",
    "connect_timeout": 3,
    # 连不上后多少秒内不再尝试（避免每轮任务都卡 3 秒握手超时）
    "retry_backoff_sec": 30,
}

# 表结构（幂等）。sql/game_ledger.sql 是给 DBA/手工建库用的同一份快照，
# 正常部署不用手跑：第一次连上库时这里会自动建。
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS ledger_event (
        id         BIGSERIAL PRIMARY KEY,
        ledger     TEXT        NOT NULL,
        day        DATE        NOT NULL,
        ts_text    TEXT        NOT NULL,
        ts         TIMESTAMPTZ NOT NULL DEFAULT now(),
        instance   TEXT        NOT NULL DEFAULT '',
        event      TEXT,
        payload    JSONB       NOT NULL DEFAULT '{}'::jsonb,
        row_key    TEXT        UNIQUE
    )
    """,
    "CREATE INDEX IF NOT EXISTS ledger_event_ledger_day_idx ON ledger_event (ledger, day, id DESC)",
    "CREATE INDEX IF NOT EXISTS ledger_event_event_idx ON ledger_event (ledger, event, day)",
    """
    CREATE TABLE IF NOT EXISTS shared_state (
        key        TEXT        PRIMARY KEY,
        value      JSONB       NOT NULL,
        version    BIGINT      NOT NULL DEFAULT 1,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_by TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS liujie_board (
        day        DATE        NOT NULL,
        sig        TEXT        NOT NULL,
        scored     TEXT,
        faction    TEXT,
        winner     TEXT,
        tier_after INT,
        claimed_by TEXT,
        claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (day, sig)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS liujie_bet (
        day        DATE        NOT NULL,
        instance   TEXT        NOT NULL,
        slot       TEXT        NOT NULL DEFAULT '',
        faction    TEXT        NOT NULL,
        amount     BIGINT      NOT NULL DEFAULT 0,
        at         TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (day, instance, slot)
    )
    """,
    "CREATE INDEX IF NOT EXISTS liujie_bet_day_idx ON liujie_bet (day)",
    # 任务当日次数（打怪 / 合欢魔主…）：主机和两台 VM 各写自己那一行，
    # 控制台一眼看到三台今天各做了几次，不用去 VM 上翻 state.json。
    """
    CREATE TABLE IF NOT EXISTS task_counter (
        day        DATE        NOT NULL,
        instance   TEXT        NOT NULL,
        task       TEXT        NOT NULL,
        value      INT         NOT NULL DEFAULT 0,
        cap        INT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (day, instance, task)
    )
    """,
    "CREATE INDEX IF NOT EXISTS task_counter_day_idx ON task_counter (day, task)",
)

_TLS = threading.local()
_DRIVER = None
_DRIVER_LOADED = False
_SCHEMA_READY = {}          # dsn → True，每个进程每库只建一次表
_FAIL_UNTIL = 0.0
_FAIL_REASON = ""
_LOCK = threading.RLock()


class _Unavailable(Exception):
    """数据库不可用（没驱动 / 连不上 / 配置关闭）：调用方一律安静降级。"""


def db_conf(cfg):
    """读取 config.yaml 的 ledger_db 段并补默认值（缺失 = 关闭）。"""
    raw = getattr(cfg, "ledger_db", None)
    if raw is None and hasattr(cfg, "raw"):
        raw = (getattr(cfg, "raw", None) or {}).get("ledger_db")
    conf = dict(_DEFAULT_CONF)
    if isinstance(raw, dict):
        for key, val in raw.items():
            if val is not None:
                conf[key] = val
    if not raw:
        conf["enabled"] = False
    return conf


def _load_driver():
    """优先 psycopg2（两端 venv 都已装），回退 psycopg3；都没有返回 None。"""
    global _DRIVER, _DRIVER_LOADED
    if _DRIVER_LOADED:
        return _DRIVER
    with _LOCK:
        if _DRIVER_LOADED:
            return _DRIVER
        try:
            import psycopg2  # noqa: F401
            _DRIVER = "psycopg2"
        except Exception:
            try:
                import psycopg  # noqa: F401
                _DRIVER = "psycopg"
            except Exception:
                _DRIVER = None
        _DRIVER_LOADED = True
    return _DRIVER


def instance_name(cfg):
    """本实例身份：WXMACRO_INSTANCE > ledger_db.instance > .wxmacro/instance.txt > 主机名。

    状态目录不参与 VM 同步，所以每台机器各自生成一份稳定 id，不必改共享的
    config.yaml；两台 VM 想区分（vm/vm2）就各自改自己的 .wxmacro/instance.txt。
    同机第二个号（config2.yaml）用 ledger_db.instance 就能和主号分开记押注
    （2026-11-26）。
    """
    env = str(os.environ.get("WXMACRO_INSTANCE") or "").strip()
    if env:
        return env[:32]
    conf = str(((getattr(cfg, "ledger_db", None) or {}).get("instance")) or "").strip()
    if conf:
        return conf[:32]
    state_dir = getattr(cfg, "state_dir", "") or ""
    path = os.path.join(state_dir, "instance.txt") if state_dir else ""
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if val:
                return val[:32]
        except OSError:
            pass
    try:
        name = (socket.gethostname() or "pc").split(".")[0]
    except Exception:
        name = "pc"
    name = "".join(ch for ch in name if ch.isalnum() or ch in "-_") or "pc"
    # macOS 的 hostname 常被设成 IP（例如 192.168.41.6），截出来只剩「192」，
    # 完全分不清是哪台机器；这种纯数字名统一换成平台名（mac / vm），
    # 两台 VM 需要区分时各自改自己的 .wxmacro/instance.txt（或设 WXMACRO_INSTANCE）。
    if name.replace("-", "").isdigit():
        name = "mac" if sys.platform == "darwin" else ("vm" if os.name == "nt" else "pc")
    if path:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(name + "\n")
        except OSError:
            pass
    return name[:32]


def _dsn(conf):
    return "host=%s port=%s dbname=%s user=%s password=%s connect_timeout=%s" % (
        conf["host"], conf["port"], conf["dbname"], conf["user"],
        conf["password"], int(conf.get("connect_timeout") or 3))


def _connect(cfg):
    conf = db_conf(cfg)
    driver = _load_driver()
    if driver is None:
        raise _Unavailable("未安装 psycopg2 / psycopg")
    try:
        if driver == "psycopg2":
            import psycopg2
            conn = psycopg2.connect(
                host=str(conf["host"]), port=int(conf["port"]),
                dbname=str(conf["dbname"]), user=str(conf["user"]),
                password=str(conf["password"]),
                connect_timeout=int(conf.get("connect_timeout") or 3),
                application_name="wxmacro:" + instance_name(cfg),
            )
            conn.autocommit = True
        else:
            import psycopg
            conn = psycopg.connect(_dsn(conf), autocommit=True,
                                   connect_timeout=int(conf.get("connect_timeout") or 3),
                                   application_name="wxmacro:" + instance_name(cfg))
    except Exception as exc:  # 连接层任何异常都算不可用
        raise _Unavailable(str(exc).strip()[:200])
    _ensure_schema(cfg, conn)
    return conn


def _ensure_schema(cfg, conn):
    conf = db_conf(cfg)
    key = "|".join(str(conf[k]) for k in ("host", "port", "dbname"))
    if _SCHEMA_READY.get(key):
        return
    try:
        cur = conn.cursor()
        try:
            for stmt in _SCHEMA:
                cur.execute(stmt)
        finally:
            cur.close()
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise _Unavailable("建表失败: %s" % str(exc).strip()[:200])
    _SCHEMA_READY[key] = True


def _conn(cfg):
    """取本线程的连接（按 dsn 缓存），失效自动重连。"""
    conf = db_conf(cfg)
    dsn = _dsn(conf)
    conn = getattr(_TLS, "conn", None)
    if conn is not None and getattr(_TLS, "dsn", None) == dsn:
        if not getattr(conn, "closed", 0):
            return conn
    conn = _connect(cfg)
    _TLS.conn = conn
    _TLS.dsn = dsn
    return conn


def _mark_fail(cfg, exc):
    global _FAIL_UNTIL, _FAIL_REASON
    conf = db_conf(cfg)
    _FAIL_UNTIL = time.time() + float(conf.get("retry_backoff_sec") or 30)
    _FAIL_REASON = str(exc)[:300]
    conn = getattr(_TLS, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _TLS.conn = None


def last_error():
    """最近一次不可用原因（控制台/诊断用）；空串表示没出错。"""
    return _FAIL_REASON


def available(cfg):
    """数据库当前是否可用（带 30 秒负缓存，失败不阻塞任务）。"""
    if not db_conf(cfg).get("enabled"):
        return False
    if _load_driver() is None:
        return False
    if time.time() < _FAIL_UNTIL:
        return False
    try:
        _conn(cfg)
        return True
    except _Unavailable as exc:
        _mark_fail(cfg, exc)
        return False
    except Exception as exc:  # 驱动内部异常同样降级
        _mark_fail(cfg, exc)
        return False


def _call(cfg, fn, default=None):
    """统一包一层：任何异常都降级成 default，绝不让台账影响主流程。"""
    if not available(cfg):
        return default
    try:
        return fn(_conn(cfg))
    except _Unavailable as exc:
        _mark_fail(cfg, exc)
        return default
    except Exception as exc:
        _mark_fail(cfg, exc)
        return default


# ---------------------------------------------------------------- 台账事件流

def _canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def row_key(ledger, row):
    """内容指纹：同一台账同一 ts 同一内容只入库一次（重复推送/重放幂等）。"""
    body = _canon(row)
    return hashlib.sha1(("%s|%s" % (ledger, body)).encode("utf-8")).hexdigest()


def _day_of(ts_text):
    head = str(ts_text or "")[:10]
    try:
        datetime.strptime(head, "%Y-%m-%d")
        return head
    except ValueError:
        return datetime.now().strftime("%Y-%m-%d")


def append(cfg, ledger, row, instance=None):
    """写一条专项台账到数据库；成功 True，降级 False（本地 jsonl 照旧写）。"""
    if not isinstance(row, dict):
        return False
    ts_text = str(row.get("ts") or datetime.now().isoformat(timespec="seconds"))
    payload = _canon(row)
    key = row_key(ledger, row)
    day = _day_of(ts_text)
    who = instance or instance_name(cfg)
    event = str(row.get("event") or "")

    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO ledger_event (ledger, day, ts_text, ts, instance, event, payload, row_key)"
                " VALUES (%s, %s::date, %s, COALESCE(%s::timestamptz, now()), %s, %s, %s::jsonb, %s)"
                " ON CONFLICT (row_key) DO NOTHING",
                (ledger, day, ts_text, ts_text, who, event or None, payload, key),
            )
            return True
        finally:
            cur.close()
    return bool(_call(cfg, run, False))


def fetch(cfg, ledger, day=None, event=None, limit=2000):
    """读台账事件（按写入顺序返回，旧→新）。不可用返回 []。"""
    limit = max(1, int(limit))

    def run(conn):
        sql = "SELECT payload FROM ledger_event WHERE ledger = %s"
        args = [ledger]
        if day:
            sql += " AND day = %s::date"
            args.append(day)
        if event:
            sql += " AND event = %s"
            args.append(event)
        sql += " ORDER BY id DESC LIMIT %s"
        args.append(limit)
        cur = conn.cursor()
        try:
            cur.execute(sql, tuple(args))
            rows = [r[0] for r in cur.fetchall()]
        finally:
            cur.close()
        rows.reverse()
        return [r for r in rows if isinstance(r, dict)]
    return _call(cfg, run, []) or []


# ---------------------------------------------------------------- 争霸共享状态

LIUJIE_TIER_KEY = "liujie_tier"


def liujie_tier(cfg):
    """共享档位 {tier, at, by}；没写过或不可用返回 None。"""
    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute("SELECT value FROM shared_state WHERE key = %s", (LIUJIE_TIER_KEY,))
            row = cur.fetchone()
        finally:
            cur.close()
        if not row or not isinstance(row[0], dict):
            return None
        val = dict(row[0])
        try:
            val["tier"] = int(val.get("tier"))
        except (TypeError, ValueError):
            return None
        return val
    return _call(cfg, run, None)


def liujie_set_tier(cfg, tier, at=None, by=None, only_if_newer=True):
    """写共享档位。only_if_newer=True 时只在 at 比库里新时覆盖（LWW）。"""
    tier = max(0, int(tier))
    at = at or datetime.now().isoformat(timespec="seconds")
    who = by or instance_name(cfg)

    def run(conn):
        cur = conn.cursor()
        try:
            if only_if_newer:
                cur.execute(
                    "INSERT INTO shared_state (key, value, updated_by) VALUES (%s, %s::jsonb, %s)"
                    " ON CONFLICT (key) DO UPDATE SET"
                    "   value = EXCLUDED.value,"
                    "   version = shared_state.version + 1,"
                    "   updated_at = now(),"
                    "   updated_by = EXCLUDED.updated_by"
                    " WHERE COALESCE(shared_state.value->>'at', '') < EXCLUDED.value->>'at'",
                    (LIUJIE_TIER_KEY, _canon({"tier": tier, "at": at, "by": who}), who),
                )
            else:
                cur.execute(
                    "INSERT INTO shared_state (key, value, updated_by) VALUES (%s, %s::jsonb, %s)"
                    " ON CONFLICT (key) DO UPDATE SET"
                    "   value = EXCLUDED.value, version = shared_state.version + 1,"
                    "   updated_at = now(), updated_by = EXCLUDED.updated_by",
                    (LIUJIE_TIER_KEY, _canon({"tier": tier, "at": at, "by": who}), who),
                )
            return True
        finally:
            cur.close()
    return bool(_call(cfg, run, False))


def liujie_settle(cfg, day, sig, scored, next_tier, faction="", winner=""):
    """原子结算一张榜单：抢到 → 按 next_tier(当前共享档位) 更新档位。

    返回 {"claimed": bool, "tier": int|None}；数据库不可用返回 None（调用方
    回退本地 state 的旧逻辑）。claimed=False 表示这张榜已经被别的实例结算过，
    此时不升降档，只把返回的共享档位同步到本地即可。

    next_tier 是回调（int|None -> int），档位阶梯规则仍然只写在 scheduler 里，
    这边只负责「加锁读 → 判重 → 写回」三件事。
    """
    who = instance_name(cfg)

    def run(conn):
        prev_auto = getattr(conn, "autocommit", True)
        try:
            conn.autocommit = False
        except Exception:
            pass
        cur = conn.cursor()
        try:
            cur.execute("SELECT value FROM shared_state WHERE key = %s FOR UPDATE", (LIUJIE_TIER_KEY,))
            row = cur.fetchone()
            cur_tier = None
            if row and isinstance(row[0], dict):
                try:
                    cur_tier = int(row[0].get("tier"))
                except (TypeError, ValueError):
                    cur_tier = None
            cur.execute(
                "INSERT INTO liujie_board (day, sig, scored, faction, winner, claimed_by)"
                " VALUES (%s::date, %s, %s, %s, %s, %s)"
                " ON CONFLICT (day, sig) DO NOTHING RETURNING 1",
                (day, sig, scored, faction, winner, who),
            )
            claimed = cur.fetchone() is not None
            new_tier = cur_tier
            if claimed:
                try:
                    new_tier = int(next_tier(cur_tier))
                except Exception:
                    new_tier = cur_tier
                if new_tier is not None:
                    at = datetime.now().isoformat(timespec="seconds")
                    cur.execute(
                        "INSERT INTO shared_state (key, value, updated_by) VALUES (%s, %s::jsonb, %s)"
                        " ON CONFLICT (key) DO UPDATE SET"
                        "   value = EXCLUDED.value, version = shared_state.version + 1,"
                        "   updated_at = now(), updated_by = EXCLUDED.updated_by",
                        (LIUJIE_TIER_KEY,
                         _canon({"tier": int(new_tier), "at": at, "by": who}), who),
                    )
                    cur.execute("UPDATE liujie_board SET tier_after = %s WHERE day = %s::date AND sig = %s",
                                (int(new_tier), day, sig))
            conn.commit()
            return {"claimed": claimed, "tier": new_tier if claimed else cur_tier}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.autocommit = prev_auto
            except Exception:
                pass
            cur.close()
    return _call(cfg, run, None)


def liujie_record_bet(cfg, day, slot, faction, amount, instance=None):
    """记一笔当日押注（同实例同 slot 覆盖，不重复累加）。"""
    who = instance or instance_name(cfg)

    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO liujie_bet (day, instance, slot, faction, amount, at)"
                " VALUES (%s::date, %s, %s, %s, %s, now())"
                " ON CONFLICT (day, instance, slot) DO UPDATE SET"
                "   faction = EXCLUDED.faction, amount = EXCLUDED.amount, at = now()",
                (day, who, str(slot or ""), faction, int(amount or 0)),
            )
            return True
        finally:
            cur.close()
    return bool(_call(cfg, run, False))


def liujie_bets(cfg, day, exclude_instance=None):
    """读当日全部（或除自己以外）押注：{side: {slot: {...}}} 的扁平列表。"""
    def run(conn):
        cur = conn.cursor()
        try:
            sql = "SELECT instance, slot, faction, amount, at FROM liujie_bet WHERE day = %s::date"
            args = [day]
            if exclude_instance:
                sql += " AND instance <> %s"
                args.append(exclude_instance)
            sql += " ORDER BY at"
            cur.execute(sql, tuple(args))
            rows = cur.fetchall()
        finally:
            cur.close()
        out = []
        for inst, slot, faction, amount, at in rows:
            out.append({
                "side": inst, "slot": slot, "faction": faction,
                "amount": int(amount or 0),
                "at": at.isoformat() if hasattr(at, "isoformat") else str(at),
            })
        return out
    return _call(cfg, run, []) or []


# ---------------------------------------------------------------- 任务次数计数

def _counter_path(cfg):
    """本地次数台账文件：``<state_dir>/task_counter.jsonl``（与 state.json 同目录）。

    2026-12-13 用户：Windows 那台没有 PostgreSQL、库 IP 也是错的，打怪等任务的
    当日次数一条都写不进库，控制台就看不到台账。现在「库不可用」时改存本地
    JSONL 文本，控制台优先读库、失败自动回落读本地文件。
    """
    base = getattr(cfg, "state_dir", "") or ""
    return os.path.join(base, "task_counter.jsonl") if base else ""


def _local_counter_rows(cfg, day=None, task=None):
    """读本地次数台账（同一 day/instance/task 多行按次数取最大合并）。"""
    path = _counter_path(cfg)
    if not path or not os.path.exists(path):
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
                except Exception:
                    continue
                if day and item.get("day") != day:
                    continue
                if task and item.get("task") != task:
                    continue
                rows.append(item)
    except OSError:
        return []
    merged = {}
    for item in rows:
        key = (item.get("day"), item.get("instance"), item.get("task"))
        cur = merged.get(key)
        if cur is None:
            merged[key] = dict(item)
            continue
        cur["value"] = max(int(cur.get("value") or 0), int(item.get("value") or 0))
        if cur.get("cap") is None:
            cur["cap"] = item.get("cap")
        if str(item.get("updated_at") or "") >= str(cur.get("updated_at") or ""):
            cur["updated_at"] = item.get("updated_at")
    return list(merged.values())


def _local_counter_write(cfg, row):
    path = _counter_path(cfg)
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _local_counter_compact(path)
        return True
    except OSError:
        return False


def _local_counter_compact(path, limit_bytes=262144):
    """文件超过 256KB 时按 (day,instance,task) 合并重写，避免每轮追加无限膨胀。"""
    try:
        if os.path.getsize(path) < limit_bytes:
            return
    except OSError:
        return
    merged = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                key = (item.get("day"), item.get("instance"), item.get("task"))
                cur = merged.get(key)
                if cur is None:
                    merged[key] = item
                    continue
                if int(item.get("value") or 0) >= int(cur.get("value") or 0):
                    merged[key] = item
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for item in merged.values():
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        try:
            os.replace(tmp, path)
        except OSError:
            # 某些沙箱/共享目录不允许原子替换：退回直写（内容已合并，丢了也只是重写）
            with open(path, "w", encoding="utf-8") as fh:
                for item in merged.values():
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError:
        pass


def set_counter(cfg, task, value, cap=None, day=None, instance=None):
    """把某任务的当日次数写进共享表 ``task_counter``（同天/同实例/同任务一行）。

    2026-11-28 用户：「打怪次数、合欢魔主次数要写数据库」——三台实例各写自己的行，
    主机控制台直接读这张表就知道两台 VM 今天到底打了几次，不用再去 VM 翻
    ``.wxmacro/state.json``（共享目录没挂上时那份数据根本拿不到）。

    value 取 GREATEST 而不是覆盖：VM 重启后本地 ``daily_tasks`` 可能被重置/回退，
    直接覆盖会让控制台看到「今天打过 6 次忽然变 0」。次数只增不减；真要清零就
    手工删当天行（``DELETE FROM task_counter WHERE day = ...``）。
    """
    task = str(task or "").strip()
    if not task:
        return False
    day = day or datetime.now().strftime("%Y-%m-%d")
    who = instance or instance_name(cfg)
    value = max(0, int(value or 0))
    cap = None if cap in (None, "") else max(0, int(cap))

    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO task_counter (day, instance, task, value, cap, updated_at)"
                " VALUES (%s::date, %s, %s, %s, %s, now())"
                " ON CONFLICT (day, instance, task) DO UPDATE SET"
                "   value = GREATEST(task_counter.value, EXCLUDED.value),"
                "   cap = COALESCE(EXCLUDED.cap, task_counter.cap),"
                "   updated_at = now()",
                (day, who, task, value, cap),
            )
            return True
        finally:
            cur.close()
    db_ok = bool(_call(cfg, run, False))
    # 库不可用（没装 PG/没库/IP 错）也照样留一份本地台账，控制台能回落读到
    local_ok = _local_counter_write(cfg, {
        "day": day, "instance": who, "task": task,
        "value": value, "cap": cap,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    })
    return db_ok or local_ok


def counters(cfg, day=None, task=None):
    """读某天（默认今天）各实例的任务次数：``[{instance, task, value, cap, updated_at}]``。

    控制台「三台实例今日次数」用；数据库不可用返回 []（页面显示未启用即可）。
    """
    day = day or datetime.now().strftime("%Y-%m-%d")

    def run(conn):
        sql = ("SELECT instance, task, value, cap, updated_at FROM task_counter"
               " WHERE day = %s::date")
        args = [day]
        if task:
            sql += " AND task = %s"
            args.append(task)
        sql += " ORDER BY task, instance"
        cur = conn.cursor()
        try:
            cur.execute(sql, tuple(args))
            rows = cur.fetchall()
        finally:
            cur.close()
        out = []
        for inst, name, value, cap, at in rows:
            out.append({
                "instance": inst,
                "task": name,
                "value": int(value or 0),
                "cap": (int(cap) if cap is not None else None),
                "updated_at": at.isoformat() if hasattr(at, "isoformat") else str(at),
            })
        return out
    rows = _call(cfg, run, []) or []
    # 2026-12-13：合并本地 JSONL 台账。没有数据库的机器（Windows 那台）只写本地，
    # 库里查不到；有库但某台连不上时，那台的记录也只存在于本地文件。
    # 同 (instance, task) 取较大次数，cap 互补，updated_at 取较新。
    merged = {}
    for row in list(rows) + _local_counter_rows(cfg, day, task):
        if task and row.get("task") != task:
            continue
        key = (row.get("instance") or "", row.get("task") or "")
        cur = merged.get(key)
        if cur is None:
            merged[key] = {
                "instance": key[0], "task": key[1],
                "value": int(row.get("value") or 0),
                "cap": (int(row["cap"]) if row.get("cap") is not None else None),
                "updated_at": row.get("updated_at") or "",
            }
            continue
        cur["value"] = max(cur["value"], int(row.get("value") or 0))
        if cur["cap"] is None and row.get("cap") is not None:
            cur["cap"] = int(row["cap"])
        if str(row.get("updated_at") or "") > str(cur.get("updated_at") or ""):
            cur["updated_at"] = row.get("updated_at")
    return sorted(merged.values(), key=lambda r: (r["task"], r["instance"]))


def recent_tasks(cfg, limit=60):
    """读最近的任务心跳：``[{instance, task, status, why, ts}]``。

    每轮任务收尾都会写一条（scheduler._note_task_result，节流 10 分钟），
    用来在远端分辨「任务根本没被调度」和「调度了但被窗口/门禁/群校验拦掉」。
    数据库不可用返回 []。
    """
    limit = max(1, min(int(limit or 60), 300))

    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT instance, payload->>'task', payload->>'status',"
                "       payload->>'why', ts"
                "  FROM ledger_event WHERE ledger = 'task'"
                " ORDER BY ts DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
        finally:
            cur.close()
        return [{
            "instance": inst,
            "task": name or "",
            "status": status or "",
            "why": why or "",
            "ts": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
        } for inst, name, status, why, ts in rows]
    return _call(cfg, run, []) or []


def stats(cfg):
    """控制台/自检用：各台账条数。不可用返回 None。"""
    def run(conn):
        cur = conn.cursor()
        try:
            cur.execute("SELECT ledger, count(*) FROM ledger_event GROUP BY ledger ORDER BY 2 DESC")
            ledgers = {name: int(n) for name, n in cur.fetchall()}
            cur.execute("SELECT count(*) FROM liujie_board")
            boards = int(cur.fetchone()[0])
            cur.execute("SELECT value FROM shared_state WHERE key = %s", (LIUJIE_TIER_KEY,))
            row = cur.fetchone()
        finally:
            cur.close()
        conf = db_conf(cfg)
        return {
            "db": "%s:%s/%s" % (conf["host"], conf["port"], conf["dbname"]),
            "instance": instance_name(cfg),
            "ledgers": ledgers,
            "liujie_boards": boards,
            "liujie_tier": (row[0] if row else None),
        }
    return _call(cfg, run, None)


def main(argv=None):
    import argparse
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from wxmacro import config as config_mod

    ap = argparse.ArgumentParser(description="共享台账数据库自检")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--check", action="store_true", help="连接并打印各台账条数")
    ap.add_argument("--init", action="store_true", help="只建表")
    args = ap.parse_args(argv)

    cfg = config_mod.Config.load(args.config)
    conf = db_conf(cfg)
    print("目标库: %s@%s:%s/%s  实例=%s" % (conf["user"], conf["host"], conf["port"],
                                          conf["dbname"], instance_name(cfg)))
    if not conf.get("enabled"):
        print("ledger_db.enabled = false，共享台账未启用")
        return 1
    if _load_driver() is None:
        print("缺少驱动：pip install psycopg2-binary")
        return 1
    try:
        conn = _connect(cfg)
    except _Unavailable as exc:
        print("连接失败：%s" % exc)
        return 1
    print("连接成功，表已就绪")
    if args.check:
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM ledger_event")
        print("ledger_event 行数: %s" % cur.fetchone()[0])
        cur.execute("SELECT count(*) FROM liujie_board")
        print("liujie_board 行数: %s" % cur.fetchone()[0])
        cur.execute("SELECT key, value FROM shared_state")
        for key, val in cur.fetchall():
            print("shared_state %s = %s" % (key, json.dumps(val, ensure_ascii=False)))
        cur.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
