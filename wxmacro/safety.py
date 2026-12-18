import hashlib
import json
import os
import random
import threading
import time
from datetime import datetime

from . import ocr

# 网页控制台改的目标群白名单单独存这里（在 .wxmacro 状态目录内）。
# VM 同步脚本 robocopy 覆盖代码与 config.yaml，但 /XD .wxmacro 排除该目录，
# 因此用户在网页上配置的群名不会被下次同步冲掉。
TARGET_OVERRIDE_FILE = "target_override.json"

# 世界boss 后台线程与主调度循环会同时改 state 并存盘，读写都走这把锁
# 防「读-改-写」交错丢计数（RLock：mark_fired 内部调 save 可重入）
_STATE_LOCK = threading.RLock()


class GuardError(Exception):
    pass


class WeChatLoggedOut(GuardError):
    """微信已退出登录/停在登录窗口：标题区必然对不上，所有发送都应暂缓等重新登录。

    继承 GuardError 保证任何没来得及单独处理的调用方仍按「拒绝发送」处理，
    绝不降级放行；调度/秘境在主路径上会先捕获本类型做挂起与限频告警。
    """


# 登录窗口特征词（2026-12-19 两台 Windows 全天被拒复盘）：只在标题校验已经失败时
# 用来区分「微信掉线停在登录窗」和「切错群/群名变了」，宁可漏判也不误判。
# 文案取自微信 4.x 登录窗（「仅传输文件」「扫码登录」）及常见中文/英文登录按钮。
LOGIN_WINDOW_HINTS = (
    "仅传输文件", "扫码登录", "手机微信扫码", "扫一扫登录", "使用手机微信",
    "切换账号", "登录其他账号", "登录其他微信", "Scan to log in", "Log in with",
)


# 上次命中的候选区域下标：校验在每条指令发送前都会跑，命中过的区域先试，
# 稳态只 OCR 一次；换了窗口布局/量准了 regions 也不会有副作用（试错就回退）。
_LAST_GOOD_PROBE = {"idx": 0}


def target_needles(cfg):
    """当前生效的目标群白名单：网页控制台覆盖优先，回退 config.yaml。

    覆盖文件在 .wxmacro 内，VM 同步脚本不会冲掉；读不到/损坏就回退配置，
    绝不因为覆盖文件出错而放行或拒绝发送。
    """
    try:
        path = os.path.join(cfg.state_dir, TARGET_OVERRIDE_FILE)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        needles = [str(x).strip() for x in (data.get("title_contains") or []) if str(x).strip()]
        if needles:
            return needles
    except (OSError, ValueError, TypeError):
        pass
    return list(cfg.target.get("title_contains") or [])


def read_target_override(cfg):
    """网页控制台的目标群设置：白名单 + 默认群 + 自动切群开关。

    读不到/损坏一律当作「没配过」交给 config 回退，绝不因为读失败而放宽校验。
    """
    try:
        path = os.path.join(cfg.state_dir, TARGET_OVERRIDE_FILE)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except (OSError, ValueError, TypeError):
        return {"needles": [], "default": "", "auto_switch": None, "exists": False}
    raw_auto = data.get("auto_switch")
    return {
        "needles": [str(x).strip() for x in (data.get("title_contains") or []) if str(x).strip()],
        "default": str(data.get("default") or "").strip(),
        "auto_switch": raw_auto if isinstance(raw_auto, bool) else None,
        "exists": True,
    }


def default_target(cfg):
    """自动切群的目标群：覆盖文件 > config target.default > 白名单第一条。"""
    override = read_target_override(cfg)
    if override["default"]:
        return override["default"]
    raw = getattr(cfg, "target", None) or {}
    val = str(raw.get("default") or "").strip() if hasattr(raw, "get") else ""
    if val:
        return val
    needles = target_needles(cfg)
    return needles[0] if needles else ""


def auto_switch_enabled(cfg):
    """不在默认群时是否自动切过去：覆盖文件 > config target.auto_switch（默认开）。"""
    override = read_target_override(cfg)
    if override["auto_switch"] is not None:
        return bool(override["auto_switch"])
    raw = getattr(cfg, "target", None) or {}
    return bool(raw.get("auto_switch", True)) if hasattr(raw, "get") else True


def target_candidates(cfg):
    """界面上可勾选的群名：config 的 title_contains 并上当前生效白名单。"""
    raw = getattr(cfg, "target", None) or {}
    base = list(raw.get("title_contains") or []) if hasattr(raw, "get") else []
    out, seen = [], set()
    for name in list(base) + list(target_needles(cfg)):
        name = str(name).strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def verify_target(cfg, title_img, needles=None):
    """发送前的第一道闸：当前显示的会话必须就是配置里的目标群。

    title_img 支持列表：capture.title_crops() 会给多个候选区域（Windows 微信
    4.x 的群名条位置不固定），任一区域命中白名单即通过；全部没命中才拒绝，
    报错里把每个区域读到什么都列出来，方便一眼看出是「区域截偏」还是
    「当前会话根本不是目标群」。

    needles：任务级目标群（2026-11-28 用户：乱斗必须在「百级群」里报名/开打）。
    传了它就只认这一条，不再「白名单任一命中」——发错群的代价最高，宁可拒发。
    """
    imgs = list(title_img) if isinstance(title_img, (list, tuple)) else [title_img]
    needles = [str(n) for n in (needles or []) if str(n).strip()] or target_needles(cfg)
    blobs = [""] * len(imgs)
    order = list(range(len(imgs)))
    last = _LAST_GOOD_PROBE.get("idx", 0)
    if 0 < last < len(imgs):
        order.remove(last)
        order.insert(0, last)
    for idx in order:
        lines = ocr.recognize(imgs[idx])
        blob = "".join(ocr.normalize(l.text) for l in lines)
        blobs[idx] = blob
        hit = next((n for n in needles if ocr.normalize(n) in blob), None)
        if hit:
            _LAST_GOOD_PROBE["idx"] = idx
            return {"matched": hit, "title_text": blob, "probe_index": idx,
                    "lines": [repr(l) for l in lines], "probes": blobs}
    msg = ("标题区没命中目标会话。识别到: %r 期望命中其一: %r。已拒绝发送。"
           % ((blobs[0] if blobs else "") or "<空>", needles))
    if len(blobs) > 1:
        msg += " 备用区域也没命中: %r" % ([b or "<空>" for b in blobs[1:]],)
    raise GuardError(msg)


def login_window_hit(blob):
    """OCR 文本命中登录窗口特征词 → 返回命中的词，否则 ""。"""
    b = ocr.normalize(blob or "")
    if not b:
        return ""
    return next((k for k in LOGIN_WINDOW_HINTS if ocr.normalize(k) in b), "")


def looks_logged_out(img):
    """整窗截图 OCR 命中登录窗口特征词 → 返回命中词，否则 ""。

    任何异常都按「没命中」处理：这只是把「掉线」和「切错群」分开的辅助判定，
    判定失败时上层仍按原来的 GuardError 拒绝发送，安全语义不变。
    """
    if img is None:
        return ""
    try:
        lines = ocr.recognize(img)
    except Exception:
        return ""
    hit = login_window_hit("".join(ocr.normalize(l.text) for l in lines))
    if hit:
        return hit
    # 「仅传输文件」这类登录窗小字整窗 OCR 可能漏读：放大 2 倍再试一次
    try:
        from . import capture

        big = capture.upscale(img, 2)
        lines = ocr.recognize(big)
    except Exception:
        return ""
    return login_window_hit("".join(ocr.normalize(l.text) for l in lines))


def fingerprint(lines):
    blob = "\n".join(ocr.normalize(l.text) for l in lines)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def layout_changed(prev, cur):
    if prev is None:
        return False
    return prev != cur


def parse_hhmm(value):
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def at_grace(cfg):
    """定点任务允许迟到多少秒仍补发；0 = 退回「只在那一分钟内」的旧行为。"""
    try:
        return float(cfg.limits.get("at_grace_sec", 240) or 0)
    except AttributeError:
        return 240.0


def pending_at_slot(task, cfg, now=None, state=None):
    """当天已到达、仍在宽限内、且还没消费的最近一个 at 时点。

    返回 (slot_key, 迟到秒数, "HH:MM")，没有则返回 None。
    旧实现只认「当前分钟字符串 == at」，一个 tick 里前面的任务发一条指令要
    30~40 秒，排在同一分钟后面的任务就被推到下一分钟、永久漏发
    （2026-11-22 08:10 的证道功德领取就是这样丢的）。
    """
    now = now or time.time()
    at_list = task.get("at") or []
    if not at_list:
        return None
    dt = datetime.fromtimestamp(now)
    # 至少覆盖时点所在那一整分钟（旧行为下限）；at_grace_sec=0 即严格一分钟。
    # 任务级 at_grace_sec 可覆盖全局：六界应援整点后到 :50 前都还能补发，
    # 会话/回复异常错过 08:00 时不必等下一个双数点（用户 2026-11-23）。
    try:
        task_grace = float(task.get("at_grace_sec"))
    except (TypeError, ValueError):
        task_grace = at_grace(cfg)
    grace = max(task_grace, 60.0)
    fired_at = None
    if state is not None:
        fired_at = (state.data.get("tasks") or {}).get(task["name"], {}).get("last_at_slot")
    day = dt.strftime("%Y-%m-%d")
    best = None
    for hhmm in at_list:
        try:
            h, m = hhmm.split(":")
            slot_ts = datetime(dt.year, dt.month, dt.day, int(h), int(m)).timestamp()
        except (ValueError, TypeError):
            continue
        delay = now - slot_ts
        if delay < 0 or delay >= grace:
            continue
        slot = "%s:%s" % (day, hhmm)
        if fired_at == slot:
            continue
        if best is None or delay < best[1]:
            best = (slot, delay, hhmm)
    return best


def in_quiet_hours(cfg, now=None):
    now = now or datetime.now()
    minutes = now.hour * 60 + now.minute
    for span in cfg.limits.get("quiet_hours") or []:
        start, end = span.split("-")
        s, e = parse_hhmm(start), parse_hhmm(end)
        if s <= e:
            if s <= minutes < e:
                return span
        elif minutes >= s or minutes < e:
            return span
    return None


def jittered_interval(base, cfg):
    pct = float(cfg.limits.get("jitter_pct", 0.0))
    lo = base * (1.0 - pct)
    hi = base * (1.0 + pct)
    val = random.uniform(lo, hi) if pct > 0 else base
    floor = float(cfg.limits.get("min_interval_sec", 0) or 0)
    return max(val, floor)


class State:
    """跨进程记账：每个任务上次执行时间、当天发送总数、上一次布局指纹。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.path = os.path.join(cfg.state_dir, "state.json")
        os.makedirs(cfg.state_dir, exist_ok=True)
        self.data = self._read()
        # task_cfg（网页开关）由网页控制台的 State 实例写；本实例只有自己
        # 调过 set_task_cfg 才允许覆盖磁盘上的那份，否则 save 时从磁盘合并
        self._cfg_touched = False

    def _read(self):
        if not os.path.exists(self.path):
            return {"tasks": {}, "daily": {}, "fingerprint": None}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {"tasks": {}, "daily": {}, "fingerprint": None}

    def _disk_task_cfg(self):
        """读磁盘上的 task_cfg；文件缺失/损坏返回 None（调用方保留内存值）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return json.load(fh).get("task_cfg")
        except Exception:
            return None

    def refresh_task_cfg(self):
        """把磁盘上的任务开关合并进内存。

        网页控制台用另一个 State 实例改开关并落盘，长驻的调度 State 看不到；
        每轮调度开始前调一次，用户在页面的开关立即生效。
        """
        disk = self._disk_task_cfg()
        if disk is not None:
            self.data["task_cfg"] = disk

    def save(self):
        with _STATE_LOCK:
            # 本实例没改过 task_cfg 就不覆盖磁盘上的开关：调度循环长驻的 State
            # 内存里是启动时的旧快照，整体写盘会把网页刚改的开关冲掉
            if not self._cfg_touched:
                disk = self._disk_task_cfg()
                if disk is not None:
                    self.data["task_cfg"] = disk
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            try:
                os.replace(tmp, self.path)
            except OSError:
                # 原子替换被拒（沙箱/杀软/文件被占用）时降级直写：宁可短暂非原子，
                # 也不能让「点启动定时循环」直接抛异常把服务卡住（2026-11-25 复现）。
                with open(self.path, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, ensure_ascii=False, indent=2, sort_keys=True)
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def get_target_contains(self, cfg):
        """目标群白名单：网页控制台改的覆盖优先，没改过就用 config.yaml 的。

        覆盖单独存 .wxmacro/target_override.json（不是 config.yaml）——
        VM 的同步脚本会 robocopy 覆盖 config.yaml，但 /XD .wxmacro 排除状态目录，
        这样用户在网页上改的群名能持久保留，不被下次同步冲掉。
        """
        return target_needles(cfg)

    def set_target_contains(self, needles):
        """保存网页改的目标群白名单；空列表不接受（发送前必须有校验目标）。"""
        return self.set_target_settings(needles)["title_contains"]

    def set_target_settings(self, needles, default=None, auto_switch=None):
        """保存目标群设置：白名单 + 默认群（自动切群的目标）+ 是否自动切群。

        默认群必须落在白名单里，否则切过去还是会被校验拒绝，纯属自相矛盾。
        """
        clean = [str(x).strip() for x in (needles or []) if str(x).strip()]
        if not clean:
            raise GuardError("群名白名单不能为空，否则发送前无法校验目标会话")
        default = str(default or "").strip()
        if default and default not in clean:
            raise GuardError("默认群 %r 不在勾选的群名里" % default)
        payload = {"title_contains": clean, "default": default}
        if isinstance(auto_switch, bool):
            payload["auto_switch"] = auto_switch
        with _STATE_LOCK:
            os.makedirs(self.cfg.state_dir, exist_ok=True)
            path = os.path.join(self.cfg.state_dir, TARGET_OVERRIDE_FILE)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            try:
                os.replace(tmp, path)
            except OSError:
                # 同 State.save：原子替换被拒时降级直写，别让「保存默认群」直接报错。
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return payload

    def last_fire(self, name):
        ts = self.data["tasks"].get(name, {}).get("last_fire")
        return float(ts) if ts else None

    def mark_fired(self, name, when=None, count=True):
        with _STATE_LOCK:
            when = when or time.time()
            self.data["tasks"].setdefault(name, {})["last_fire"] = when
            day = datetime.fromtimestamp(when).strftime("%Y-%m-%d")
            if count:
                # count=False：这次只是尝试（routine 返回 skipped，如打怪被
                # 「不在副本」拦回），冷却照记但不算进 daily_max 配额
                self.data["daily"][day] = self.data["daily"].get(day, 0) + 1
                per = self.data.setdefault("daily_tasks", {}).setdefault(name, {})
                per[day] = per.get(day, 0) + 1
            self.save()

    def consume_slot(self, task, now=None, slot=None):
        """消耗 at 时点但不计发送数：任务被拒/被禁发时用它防重试风暴。

        必须标记「实际命中的那个时点」而不是当前分钟：补发可能发生在 08:11，
        若按当前分钟写 last_at_slot 就永远匹配不上 08:10，下一 tick 会重复发。
        """
        with _STATE_LOCK:
            now = now or time.time()
            if slot is None:
                hit = pending_at_slot(task, getattr(self, "cfg", None), now, self)
                slot = hit[0] if hit else None
            if slot:
                self.data["tasks"].setdefault(task["name"], {})["last_at_slot"] = slot
                self.save()

    def task_cfg(self, name):
        """任务级运行配置：网页控制台每个任务 tab 里改的启用开关和时间。"""
        return dict(self.data.setdefault("task_cfg", {}).get(name) or {})

    def set_task_cfg(self, name, patch):
        with _STATE_LOCK:
            self._cfg_touched = True
            cur = self.data.setdefault("task_cfg", {}).setdefault(name, {})
            for key, val in (patch or {}).items():
                # None = 撤销这项覆盖，回退 config.yaml（不能只存 None：
                # effective_tasks 用 `"at" in ov` 判断是否覆盖过，存 None 会让
                # 时间变成空列表，任务永远不触发）
                if val is None:
                    cur.pop(key, None)
                else:
                    cur[key] = val
            self.save()

    def sent_today(self, now=None):
        day = (now or datetime.now()).strftime("%Y-%m-%d")
        return self.data["daily"].get(day, 0)

    def task_sent_today(self, name, now=None):
        day = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d")
        return self.data.get("daily_tasks", {}).get(name, {}).get(day, 0)

    @property
    def fingerprint(self):
        return self.data.get("fingerprint")

    @fingerprint.setter
    def fingerprint(self, value):
        with _STATE_LOCK:
            self.data["fingerprint"] = value
            self.save()

    def due(self, task, cfg, now=None):
        now = now or time.time()
        # 周常活动（如周六西行证道）：非活动日直接不 due，连日志都不写
        weekdays = task.get("weekdays")
        if weekdays is not None:
            wd = datetime.fromtimestamp(now).weekday()
            if wd not in [int(x) for x in weekdays]:
                return False, "非活动日（weekday=%d）" % wd
        # 回复说「活动已结束」就当天停机（scheduler.apply_reply_halt 写入）。
        # 邪族/世界 boss 一般 15 分钟结束，窗口只是上界，命中后不再空发到窗口末尾。
        halt = (self.data.get("task_halt") or {}).get(task["name"])
        if halt and halt == datetime.fromtimestamp(now).strftime("%Y-%m-%d"):
            return False, "今日已停机（回复显示活动已结束）"
        # 所有带 window 的任务（乱斗/争霸/西行闯劫难…）窗口外一律静默不 due。
        # 以前 execute_task 每个 tick 记一条 window_skip + task_fire，一天刷几千条；
        # execute_task 里的 window 门禁保留作手动「立即执行」的兜底。
        if task.get("window") and not in_window(task, now):
            return False, "非活动时段（%s）" % " ".join(task["window"])
        cap = int(task.get("daily_max") or 0)
        if cap and self.task_sent_today(task["name"], now) >= cap:
            return False, "今日已达任务上限 %d 次" % cap
        # routine 可写 tasks[name].next_fire_at：冷却跳过后按游戏真实冷却到点重排，
        # 不再死等 interval_sec。西行闯劫难游戏 CD ~8.5 分钟 < 配置 10 分钟，死等会
        # 白空出一段无冷却窗口，用户被迫手动发；到点即放行并绕过 interval 本轮。
        # 这里只读不写（网页状态轮询也会调 due），覆盖由 routine 进函数时消费掉。
        override = self.data.get("tasks", {}).get(task["name"], {}).get("next_fire_at")
        if override is not None:
            override = float(override)
            if now < override:
                return False, "冷却重试中（剩 %.0fs）" % (override - now)
            return True, "冷却结束，立即重试"
        last = self.last_fire(task["name"])
        interval = float(task.get("interval_sec") or 0)
        if interval and last is not None:
            elapsed = now - last
            if elapsed < interval:
                return False, "距上次 %.0fs / 需 %ds" % (elapsed, int(interval))
        if interval and last is None:
            return True, "首次"
        at_list = task.get("at") or []
        if at_list:
            hit = pending_at_slot(task, cfg, now, self)
            if hit:
                return True, "命中时间点 %s（迟到 %.0fs）" % (hit[2], hit[1])
            return False, "未到 at 时点 " + " ".join(at_list)
        return True, "无节流条件"


def in_window(task, now=None):
    """任务的 HH:MM 窗口是否命中（支持跨零点），供 due 静默过滤周常任务。"""
    dt = datetime.fromtimestamp(now or time.time())
    minutes = dt.hour * 60 + dt.minute
    for span in task.get("window") or []:
        start, end = span.split("-")
        s, e = parse_hhmm(start), parse_hhmm(end)
        if s <= e:
            if s <= minutes < e:
                return True
        elif minutes >= s or minutes < e:
            return True
    return False


def check_daily_limit(cfg, state):
    cap = int(cfg.limits.get("per_day_max", 0) or 0)
    if cap and state.sent_today() >= cap:
        raise GuardError("今日已发送 %d 条，达到上限 %d，停止。" % (state.sent_today(), cap))
