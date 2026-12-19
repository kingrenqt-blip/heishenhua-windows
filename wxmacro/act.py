"""Windows 独立版输入层：SendInput 点击/按键 + 剪贴板粘贴。

与 Mac 版 act.py 的公开接口逐字对齐，FairReentrantLock 与
composer_blob → _outgoing_blob 的全部业务逻辑原样复用。差异：
  - Cmd 组合改为 Ctrl 组合（cmd() 同名保留）；
  - CGEvent 换成 SendInput 结构体，ctypes.windll 全部函数内惰性访问；
  - 所有 down/up 用 try/finally 严格配对，并提供 release_all() 兜底复位。
"""
import atexit
import collections
import contextlib
import contextvars
import ctypes
import os
import re
import threading
import time
from ctypes import wintypes

try:                      # 仅用于跨进程发送锁（同机跑第二个号）
    import msvcrt
except ImportError:       # pragma: no cover - 非 Windows 环境导入本模块时
    msvcrt = None


class FairReentrantLock:
    """可重入的 FIFO 轮转锁：一个事务跑完，必须把窗口让给已在排队的任务。

    原生 RLock 不保证排队顺序——秘境等回复最多 15 秒、世界boss 一轮多次查询，
    这类长事务反复抢锁时别的任务可能连着几轮拿不到窗口。这里给每个等待者发
    一张票：释放后即便本线程立刻再 acquire，也排到队尾，于是秘境 / 世界boss /
    定时循环严格「轮着做」，而不是谁手快谁一直占着。

    可重入是硬要求：事务内部还会调 scheduler.prepare、连续查询，它们也加锁，
    同一线程重入不能再排一次队（否则自己等自己）。
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._owner = None
        self._depth = 0
        self._queue = collections.deque()

    @property
    def owner(self):
        with self._cond:
            return self._owner

    @property
    def depth(self):
        with self._cond:
            return self._depth

    @property
    def waiting(self):
        with self._cond:
            return len(self._queue)

    def acquire(self, *args, **kwargs):
        tid = threading.get_ident()
        with self._cond:
            if self._owner == tid:
                self._depth += 1
                return True
            ticket = object()
            self._queue.append(ticket)
            try:
                while self._owner is not None or self._queue[0] is not ticket:
                    self._cond.wait()
            except BaseException:
                # 等待被中断（Ctrl+C 等）：撤掉自己的票并唤醒后来者，否则队列会卡死
                try:
                    self._queue.remove(ticket)
                except ValueError:
                    pass
                self._cond.notify_all()
                raise
            self._queue.popleft()
            self._owner = tid
            self._depth = 1
            return True

    def release(self):
        with self._cond:
            if self._owner != threading.get_ident():
                raise RuntimeError("SEND_LOCK 只能由持有它的线程释放")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cond.notify_all()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


def _make_send_lock():
    """严格轮转出问题时，WXMACRO_FAIR_LOCK=0 可一键回退到原生 RLock。"""
    if os.environ.get("WXMACRO_FAIR_LOCK", "1") == "0":
        return threading.RLock()
    return FairReentrantLock()


class ProcessSendLock:
    """跨进程发送锁：同一台机器跑第二个号时，两个实例不能同时往微信窗口打字。

    行为与 Mac 版 act.ProcessSendLock 一致，只是底层换成 msvcrt.locking
    （Windows 没有 fcntl）。先拿进程内锁再拿文件锁，避免同进程两线程
    互相等成死锁；同线程可重入，只在最外层真正锁文件。
    """

    def __init__(self, inner, path=None):
        self.inner = inner
        self.path = path or os.environ.get(
            "WXMACRO_INPUT_LOCK", os.path.join(os.path.expanduser("~"), ".wxmacro", "input.lock"))
        self._depth = 0
        self._fh = None

    def _lock_file(self):
        if self._fh is not None:
            return
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            fh = open(self.path, "a+")
            if msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            self._fh = fh
        except (OSError, IOError):
            self._fh = None

    def _unlock_file(self):
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            fh.close()
        except (OSError, IOError):
            pass

    def acquire(self, blocking=True):
        self.inner.acquire()
        try:
            self._lock_file()
        except BaseException:
            self.inner.release()
            raise
        self._depth += 1
        return True

    def release(self):
        self._depth = max(0, self._depth - 1)
        try:
            if self._depth == 0:
                self._unlock_file()
        finally:
            self.inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# 全局发送锁：定时循环（世界boss等）与秘境任务可并行，但同一时刻只允许
# 一个「发指令+读回复」事务，避免两个循环同时往输入框打字互相覆盖；
# 事务之间按排队顺序轮转，谁都不独占（见 FairReentrantLock）
# 2026-11-26：外面再套一层跨进程文件锁，同机第二个号才不会和主号抢键盘。
SEND_LOCK = ProcessSendLock(_make_send_lock())

# Windows 虚拟键码；cmd() 在 Windows 上语义为 Ctrl 组合键，同名保留以对齐接口
KEY_A, KEY_V, KEY_RETURN = 0x41, 0x56, 0x0D
KEY_F, KEY_ESCAPE = 0x46, 0x1B
KEY_CMD = 0x11  # VK_CONTROL
KEY_DELETE, KEY_FORWARD_DELETE = 0x2E, 0x2E
COMPOSER_PLACEHOLDER = ""  # 实际占位文案从 cfg.send.composer_placeholder 读
SHORT_UNREADABLE_LEN = 2
HID = 0
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEY_SHIFT, KEY_OPTION, KEY_CONTROL = 0x10, 0x12, 0x11
KEY_RIGHT_CMD, KEY_RIGHT_SHIFT, KEY_RIGHT_OPTION, KEY_RIGHT_CONTROL = 0x11, 0x10, 0x12, 0x11
RELEASE_KEYS = (KEY_CONTROL, KEY_SHIFT, 0x12, 0xA2, 0xA3)  # Ctrl / Shift / Alt / LCtrl / RCtrl


class ActError(Exception):
    pass


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _user32():
    """仅在 Windows 运行时调用；macOS 上导入本模块不会触发。"""
    return ctypes.windll.user32


def _post(event):
    """发送一个输入事件：("mouse", flags, x, y) 或 ("key", vk, scan, flags)。"""
    inp = _INPUT()
    if event[0] == "mouse":
        _, flags, x, y = event
        if flags == MOUSEEVENTF_MOVE:
            _user32().SetCursorPos(int(x), int(y))
            return
        inp.type = INPUT_MOUSE
        inp.u.mi.dwFlags = flags
    else:
        _, vk, scan, flags = event
        inp.type = INPUT_KEYBOARD
        inp.u.ki.wVk = vk
        inp.u.ki.wScan = scan
        inp.u.ki.dwFlags = flags
    _user32().SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _point_xy(pt):
    try:
        return float(pt.x), float(pt.y)
    except AttributeError:
        return float(pt[0]), float(pt[1])


def pointer_location():
    """当前光标屏幕坐标，用于事务结束后把鼠标还给用户。"""
    try:
        pt = wintypes.POINT()
        if _user32().GetCursorPos(ctypes.byref(pt)):
            return (pt.x, pt.y)
    except Exception:
        pass
    return None


def restore_pointer(pt):
    if pt is None:
        return
    try:
        x, y = _point_xy(pt)
        _post(("mouse", MOUSEEVENTF_MOVE, x, y))
    except Exception:
        pass


def release_all():
    """无条件抬起可能残留的鼠标左键与所有修饰键（幂等、吞异常）。"""
    try:
        _post(("mouse", MOUSEEVENTF_LEFTUP, 0, 0))
    except Exception:
        pass
    for code in RELEASE_KEYS:
        try:
            _post(_keycode_event(None, code, False))
        except Exception:
            pass


# ---- 输入按下态看门狗（与 Mac 版逻辑逐字对齐）------------------------------
# SendInput 的 down 是系统级全局状态；主线程卡死时 up 发不出来，用户连切终端
# 强杀都做不到（「鼠标卡死」）。try/finally 只在 Python 层有效，native 卡死救
# 不了，用独立 daemon 线程盯着：down 前登记时间戳，配对 up 后清除；超时强制
# release_all，把鼠标还给系统。
_PENDING = {"at": 0.0, "desc": ""}
_PENDING_LOCK = threading.Lock()
STUCK_TIMEOUT = 3.0
_WATCHDOG_STARTED = False


def _mark_down(desc=""):
    with _PENDING_LOCK:
        _PENDING["at"] = time.monotonic()
        _PENDING["desc"] = desc


def _mark_up():
    with _PENDING_LOCK:
        _PENDING["at"] = 0.0
        _PENDING["desc"] = ""


def _watchdog_tick(now=None):
    """执行一次检查：发现卡住的 down 就强制复位并返回描述，否则返回 None。"""
    now = now if now is not None else time.monotonic()
    with _PENDING_LOCK:
        at, desc = _PENDING["at"], _PENDING["desc"]
    if at and now - at > STUCK_TIMEOUT:
        release_all()
        _mark_up()
        return desc
    return None


def _input_watchdog():
    while True:
        time.sleep(0.5)
        try:
            desc = _watchdog_tick()
            if desc:
                try:
                    import sys
                    print("[input-watchdog] %s 按下超过 %.0fs 未释放，已强制复位"
                          % (desc or "输入", STUCK_TIMEOUT), file=sys.stderr, flush=True)
                except Exception:
                    pass
        except Exception:
            pass


def start_input_watchdog():
    """幂等启动看门狗；act 被 import 时自动调一次，外部也可显式调用。"""
    global _WATCHDOG_STARTED
    if _WATCHDOG_STARTED:
        return
    _WATCHDOG_STARTED = True
    threading.Thread(target=_input_watchdog, daemon=True, name="input-watchdog").start()


def click(x, y, pause=0.12):
    _post(("mouse", MOUSEEVENTF_MOVE, float(x), float(y)))
    time.sleep(0.03)
    _mark_down("鼠标左键")
    try:
        _post(("mouse", MOUSEEVENTF_LEFTDOWN, 0, 0))
        time.sleep(pause)
    finally:
        # 异常/中断也必须抬起左键，否则整个系统的鼠标卡在按下态
        try:
            _post(("mouse", MOUSEEVENTF_LEFTUP, 0, 0))
        finally:
            _mark_up()


def _keycode_event(src, code, down):
    """保留 Mac 版同名构造接口；src 在 Windows 上不使用。"""
    return ("key", int(code), 0, 0 if down else KEYEVENTF_KEYUP)


def key(code, repeat=1):
    for _ in range(repeat):
        _mark_down("按键 %s" % code)
        try:
            _post(_keycode_event(None, code, True))
            time.sleep(0.03)
        finally:
            try:
                _post(_keycode_event(None, code, False))
            finally:
                _mark_up()
        time.sleep(0.05)


def cmd(code):
    """Windows 语义：按住 Ctrl 再敲键（Ctrl+A / Ctrl+V）。异常也要抬起 Ctrl。"""
    _mark_down("Ctrl")
    try:
        _post(_keycode_event(None, KEY_CMD, True))
        time.sleep(0.08)
        for c, is_down in ((code, True), (code, False)):
            _post(_keycode_event(None, c, is_down))
            time.sleep(0.08)
    finally:
        try:
            _post(_keycode_event(None, KEY_CMD, False))
            time.sleep(0.08)
        finally:
            _mark_up()


def _utf16_units(ch):
    raw = ch.encode("utf-16-le")
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def inject_text(text):
    """KEYEVENTF_UNICODE 逐 UTF-16 码元注入中文。"""
    if "\n" in text or "\r" in text:
        raise ActError("指令里不能含换行，避免误触发发送")
    for ch in text:
        for unit in _utf16_units(ch):
            _post(("key", 0, unit, KEYEVENTF_UNICODE))
            _post(("key", 0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))


def press_return():
    key(KEY_RETURN)


# ---- 控制台启停与抢前台开关 --------------------------------------------------
# 2026-12-08 用户：控制台点「停止」后不要再把微信切回前台——停止时还有在途的
# 技能连发/收尾动作，一抢前台就把用户正在用的窗口顶掉；只有点「启动」才恢复。
# 手动执行任务由 webui 用 activation_allowed_for_action 临时放行。
_ACTIVATION_DEFAULT = {"allowed": True}
_activation_ctx = contextvars.ContextVar("act_activation", default=None)


def set_activation_allowed(allowed):
    """全局开关：控制台停止置 False，启动置 True。"""
    _ACTIVATION_DEFAULT["allowed"] = bool(allowed)


def activation_allowed():
    """当前线程是否允许把微信抢到前台（线程内临时放行优先）。"""
    local = _activation_ctx.get()
    if local is not None:
        return bool(local)
    return bool(_ACTIVATION_DEFAULT["allowed"])


@contextlib.contextmanager
def activation_allowed_for_action():
    """手动执行任务时临时允许抢前台，结束后恢复停止前的开关。"""
    token = _activation_ctx.set(True)
    try:
        yield
    finally:
        _activation_ctx.reset(token)


def focus_app(pid):
    """Windows 版按 pid 找到顶层窗口并激活（保留 Mac 版同名接口）。"""
    if not activation_allowed():
        return False
    try:
        from . import capture

        hwnd = None
        for row in capture._query(include_minimized=True):
            if int(row["pid"]) == int(pid):
                hwnd = wintypes.HWND(row["hwnd"])
                break
        if hwnd is None:
            return False
        u = _user32()
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)
        u.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def frontmost_pid():
    try:
        u = _user32()
        hwnd = u.GetForegroundWindow()
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return None


_ax_cache = {"at": 0.0, "trusted": None}


def ax_trusted():
    """Windows 没有辅助功能授权模型，返回 True 不拦输入。

    注意：以管理员权限运行时 UIPI 会阻止向普通权限的微信发送输入，
    doctor 里会提示用普通权限启动。
    """
    return True


def _responsible_app_name():
    return "微信自动化控制台（Windows）"


def ensure_frontmost(win, tries=2):
    """激活微信并确认它真的到了前台；抢不到就返回 False，调用方放弃点击。

    2026-11-22 二次事故：capture.ensure_frontmost 已改成 PID 判定 +
    AttachThreadInput，但发送路径 act.focus_app 还在裸调 SetForegroundWindow，
    Windows 前台锁定下照样抢不到焦点，每次发送都在 focus_and_type 里 ActError。
    这里统一委托给 capture 的强置前实现；保留旧路径仅作异常兜底。
    """
    if not activation_allowed():
        return False
    try:
        from . import capture

        ok, _msg = capture.ensure_frontmost(win, tries=tries)
        if ok:
            return True
    except Exception:
        pass
    for _ in range(max(1, tries)):
        focus_app(win.pid)
        time.sleep(0.4)
        if frontmost_pid() == win.pid:
            return True
    return False


# 左侧会话列表区域：x 到 0.27（再往右是聊天区），y 从搜索框下方开始
SESSIONS_REGION_DEFAULT = (0.005, 0.075, 0.270, 0.960)


def sessions_region(cfg):
    regions = getattr(cfg, "regions", None) or {}
    rect = regions.get("sessions") if hasattr(regions, "get") else None
    base = (float(rect["x0"]), float(rect["y0"]), float(rect["x1"]), float(rect["y1"])) \
        if rect else SESSIONS_REGION_DEFAULT
    # 同 capture.fit_region：窗口变小/高 DPI 时列表占比变大，比例区域要跟着放大
    try:
        from . import capture
        fix = getattr(capture, "fit_region", None)
        if fix is not None:
            return fix(cfg, "sessions", base)
    except Exception:
        pass
    return base


# 会话列表滚动（2026-11-28，与 Mac 端同规则）：目标群被挤到列表下面时翻出来。
SWITCH_SCROLL_NOTCHES = 5
SWITCH_SCROLL_ROUNDS = 4


def scroll_at(x, y, notches):
    """在 (x, y) 处滚动滚轮：notches>0 向上翻（看更早的会话），<0 向下。"""
    _post(("mouse", MOUSEEVENTF_MOVE, float(x), float(y)))
    time.sleep(0.05)
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi.dwFlags = MOUSEEVENTF_WHEEL
    inp.u.mi.mouseData = (int(notches) * WHEEL_DELTA) & 0xFFFFFFFF
    _user32().SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _match_search_row(lines, name):
    """在 OCR 结果里定位目标群那一行：优先完全一致，其次唯一包含，否则算失败。

    宁可切不过去也不能切错：①群 / 2群 只差一个字，模糊匹配到隔壁群同样能
    通过白名单校验，那就真发错群了。
    """
    from . import ocr

    def key(text):
        return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", ocr.normalize(text))

    want = key(name)
    if not want:
        return None
    exact, partial = None, []
    for line in lines:
        if "搜索网络" in line.text:
            continue
        text = key(line.text)
        if not text:
            continue
        if text == want:
            exact = line
            break
        if want in text or text in want:
            partial.append(line)
    if exact is not None:
        return exact
    return partial[0] if len(partial) == 1 else None


# 顶部搜索框兜底切群（2026-12-18 用户要求：不要用固定坐标找群，走顶部搜索框输入群名）。
# 列表匹配不上的常见原因：①②圈号被 OCR 读丢、群名带 emoji、同名前缀的两个群互相
# 干扰成「多义匹配」、群沉到列表很后面。这些用搜索都能直接定位。
# Windows 微信点搜索结果直接切主窗口会话；Mac 微信 4.x 可能开「搜一搜」新窗口，
# 所以 Mac 默认不启用，配置 target.search_switch=true 才打开。
SEARCH_BOX_REGION = (0.0, 0.0, 0.32, 0.10)      # 顶部左侧搜索框（占位文字「搜索」）
SEARCH_RESULT_REGION = (0.0, 0.03, 0.45, 0.85)  # 搜索下拉结果面板
# 结果区里的分类标题/入口，不是可点的会话行
SEARCH_NOISE = ("搜索网络", "搜一搜", "更多", "聊天记录", "联系人", "公众号", "群聊")
# 搜索视图残留特征（2026-12-19 日志复盘：飞龙在天2 06:43 搜索没找到群后，窗口停在
# 搜索页不放，标题区只能读到「ai搜西」「<空>」，后续切群/会话校验连续失败）
SEARCH_VIEW_HINTS = ("搜索网络", "搜一搜", "AI搜索", "ai搜索", "聊天记录")


def _close_search(win, wait=0.25):
    """清空搜索框并退出搜索视图，避免微信停在搜索结果页不放。"""
    from . import capture, ocr

    cmd(KEY_A)
    key(KEY_DELETE)
    time.sleep(wait)
    for _ in range(3):
        key(KEY_ESCAPE)
        time.sleep(wait)
        try:
            img = capture.capture(win)
            text = "".join(l.text for l in ocr.recognize(
                capture.crop_ratio(img, SEARCH_RESULT_REGION)))
        except Exception:
            return
        if not any(t in text for t in SEARCH_VIEW_HINTS):
            return


def _search_switch_enabled(cfg):
    raw = getattr(cfg, "target", None) or {}
    val = raw.get("search_switch") if hasattr(raw, "get") else None
    if val is not None:
        return bool(val)
    return os.name == "nt"


def _focus_search_box(cfg, win):
    """优先用 OCR 点「搜索」占位框，比直接发 Ctrl/Cmd+F 可靠——快捷键失灵时群名会
    被敲进聊天输入框。找不到占位文字（已聚焦/有内容）就退回快捷键。"""
    from . import capture, ocr

    img = capture.capture(win)
    scale = capture.pixel_scale(win, img)
    full = capture.size_of(img)
    ox, oy, _, _ = capture.rect_from_region(SEARCH_BOX_REGION, full)
    for line in ocr.recognize(capture.crop_ratio(img, SEARCH_BOX_REGION)):
        if "搜索" not in line.text:
            continue
        sx, sy = to_screen(win, scale, ox + line.x + line.w / 2.0, oy + line.y + line.h / 2.0)
        click(sx, sy, pause=0.1)
        time.sleep(0.3)
        return True
    return False


def _switch_via_search(cfg, win, name, wait=1.0):
    """列表里翻不到时：顶部搜索框输入群名 → 点匹配的那条结果。找不到返回 False。"""
    from . import capture, ocr

    if not _focus_search_box(cfg, win):
        cmd(KEY_F)
        time.sleep(0.4)
    cmd(KEY_A)          # 清掉上次搜索残留，再敲本次群名
    key(KEY_DELETE)
    time.sleep(0.15)
    inject_text(name)
    time.sleep(1.2)     # 等搜索结果出来
    img = capture.capture(win)
    scale = capture.pixel_scale(win, img)
    full = capture.size_of(img)
    raw = ocr.recognize(capture.crop_ratio(img, SEARCH_RESULT_REGION))
    # 2026-12-19 日志复盘：搜索面板下部「聊天记录」是消息片段，点进去会打开提到群名
    # 的那个旧会话（切柴鸡部落宗门群却落到星辰备用群/1群）。只认「聊天记录」小节之前
    # 的联系人/群聊结果；没读到该小节才退回全量过滤。
    lines = []
    for l in raw:
        if "聊天记录" in l.text:
            break
        if any(t in l.text for t in SEARCH_NOISE):
            continue
        lines.append(l)
    if not lines:
        lines = [l for l in raw if not any(t in l.text for t in SEARCH_NOISE)]
    line = _match_search_row(lines, name)
    if line is None:
        # 没找到：清空文字并彻底退出搜索视图，避免窗口停在搜索页导致后续全被拒
        _close_search(win)
        return False
    ox, oy, _, _ = capture.rect_from_region(SEARCH_RESULT_REGION, full)
    sx, sy = to_screen(win, scale, ox + line.x + line.w / 2.0, oy + line.y + line.h / 2.0)
    origin = pointer_location() if _restore_pointer_enabled(cfg) else None
    try:
        click(sx, sy, pause=0.15)
        time.sleep(max(0.5, float(wait)))
    finally:
        if origin is not None:
            restore_pointer(origin)
    return True


def switch_chat(cfg, win, name, wait=1.0):
    """在左侧会话列表里点目标群那一行，把会话切过去（自动切群用）。

    刻意不走顶部搜索：微信 4.x 里点搜索结果会另开一个「搜一搜」窗口，主窗口
    并不切换，反而让后续 capture.find_window 抓到错窗口（Mac 端实机验证）。
    列表点击不开新窗口、不输入文字，也不会扰动输入框。

    只负责「切」，不负责校验：调用方必须重新截图走 safety.verify_target，
    标题对不上就绝不能继续发送——切错群发指令是这套系统最贵的错误。
    """
    from . import capture, ocr

    name = str(name or "").strip()
    if not name:
        raise ActError("切群失败：默认群名为空")

    if not ensure_frontmost(win):
        raise ActError("切群失败：微信窗口没能切到前台（可能被别的应用占着）")

    img = capture.capture(win)
    scale = capture.pixel_scale(win, img)
    full = capture.size_of(img)
    region = sessions_region(cfg)
    ox, oy, rw, rh = capture.rect_from_region(region, full)
    line = _match_search_row(ocr.recognize(capture.crop_ratio(img, region)), name)
    if line is None:
        # 第一屏没有就上下翻列表再找（用户 2026-11-28：乱斗必须在百级群里做，
        # 那个群常常被挤到下面，以前直接判失败 → 报名都发不出去）。
        # 滚动点取会话列表区域的正中，避免滚到消息区/侧边栏上。
        cx = win.x + (ox + rw * 0.5) / scale
        cy = win.y + (oy + rh * 0.5) / scale
        for direction in (1, -1):
            for _ in range(SWITCH_SCROLL_ROUNDS):
                scroll_at(cx, cy, direction * SWITCH_SCROLL_NOTCHES)
                time.sleep(0.45)
                img = capture.capture(win)
                scale = capture.pixel_scale(win, img)
                full = capture.size_of(img)
                ox, oy, rw, rh = capture.rect_from_region(region, full)
                cx = win.x + (ox + rw * 0.5) / scale
                cy = win.y + (oy + rh * 0.5) / scale
                line = _match_search_row(ocr.recognize(capture.crop_ratio(img, region)), name)
                if line is not None:
                    break
            if line is not None:
                break
    if line is None:
        # 列表翻遍也没有：走顶部搜索框再试一次（2026-12-18）。Mac 默认不启用。
        if _search_switch_enabled(cfg) and _switch_via_search(cfg, win, name, wait=wait):
            return True
        raise ActError("切群失败：左侧会话列表里没看到「%s」（上下翻过列表也没有，搜索同样没结果）" % name)

    # 滚动后列表还可能惯性位移：点之前再截一次重新定位，宁可多跑一次 OCR，
    # 也不能点错行（2026-11-28 实测：滚动后直接点，落在隔壁那群上）
    time.sleep(0.35)
    img2 = capture.capture(win)
    scale2 = capture.pixel_scale(win, img2)
    full2 = capture.size_of(img2)
    ox2, oy2, _, _ = capture.rect_from_region(region, full2)
    line2 = _match_search_row(ocr.recognize(capture.crop_ratio(img2, region)), name)
    if line2 is not None:
        line, scale, full, ox, oy = line2, scale2, full2, ox2, oy2

    # 横向固定点列表列中部：文字本身可能只占左侧一小段，点行内任意位置都能选中
    sx, sy = to_screen(win, scale, full[0] * 0.13, oy + line.y + line.h / 2.0)
    origin = pointer_location() if _restore_pointer_enabled(cfg) else None
    try:
        click(sx, sy, pause=0.15)
        time.sleep(max(0.5, float(wait)))
    finally:
        if origin is not None:
            restore_pointer(origin)
    return True


def snap(cfg, win):
    """重新定位微信窗口（用户可能中途拖动/缩放，坐标会过时）并截图。"""
    from . import capture

    try:
        fresh = capture.find_window(cfg)
    except (capture.WindowNotFound, capture.PermissionLikelyMissing) as exc:
        raise ActError("定位微信窗口失败：%s" % exc)
    img = capture.capture(fresh)
    return fresh, img, capture.pixel_scale(fresh, img)


class Clipboard:
    """粘贴中文最稳，但必须把用户原剪贴板还回去（Windows CF_UNICODETEXT）。"""

    STRING = "CF_UNICODETEXT"
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    def __enter__(self):
        self.saved = self._read()
        self.touched = False
        return self

    @staticmethod
    def _kernel32():
        k = ctypes.windll.kernel32
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = [ctypes.c_void_p]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        return k

    def _read(self):
        u, k = _user32(), self._kernel32()
        u.GetClipboardData.restype = ctypes.c_void_p
        if not u.OpenClipboard(None):
            return None
        try:
            handle = u.GetClipboardData(self.CF_UNICODETEXT)
            if not handle:
                return None
            ptr = k.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.c_wchar_p(ptr).value
            finally:
                k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()

    def write(self, text):
        u, k = _user32(), self._kernel32()
        data = (text or "").encode("utf-16-le") + b"\x00\x00"
        handle = k.GlobalAlloc(self.GMEM_MOVEABLE, len(data))
        ptr = k.GlobalLock(handle)
        if not ptr:
            raise ActError("分配剪贴板内存失败")
        ctypes.memmove(ptr, data, len(data))
        k.GlobalUnlock(handle)
        if not u.OpenClipboard(None):
            raise ActError("打开剪贴板失败")
        try:
            u.EmptyClipboard()
            u.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
            u.SetClipboardData(self.CF_UNICODETEXT, handle)
            self.touched = True
        finally:
            u.CloseClipboard()

    def __exit__(self, *_):
        # 微信刚收到粘贴内容，太早恢复会覆盖；等事件落定再还原
        time.sleep(0.35)
        if self.touched and self.saved:
            try:
                self.write(self.saved)
            except Exception:
                pass
        return False


def to_screen(win, scale, px, py):
    """整幅截图像素坐标 -> 全局屏幕点坐标。"""
    return (win.x + px / scale, win.y + py / scale)


def screen_point(win, scale, full_size, region, rel_x, rel_y):
    """裁剪子图内的像素坐标 -> 全局屏幕点坐标，必须加回裁剪偏移。"""
    from .capture import rect_from_region

    ox, oy, _, _ = rect_from_region(region, full_size)
    return to_screen(win, scale, ox + rel_x, oy + rel_y)


def composer_region(cfg, win):
    """自适应输入框区域：按「距窗口边缘的固定像素」换算成比例。

    微信输入框贴着窗口底部、高度固定，左侧会话列表也是固定宽度。纯比例
    定位时窗口一缩放，输入框就漂出区域（2026-11-22 VM 事故：读到 boss 伤害
    而非草稿）。改用固定像素锚定后：
      - 窗口移动：capture() 按窗口矩形裁剪，内容不变，区域天然跟随；
      - 窗口缩放：输入框/会话列表像素高度不变，距底/距左像素恒定，自动对准。
    未配置 send.composer_anchor 时退回 config 比例区域（Mac 端维持原行为）。
    """
    try:
        base = cfg.region("composer")
    except Exception:
        base = (0.260, 0.855, 0.950, 0.945)
    send_cfg = getattr(cfg, "send", None) or {}
    anchor = send_cfg.get("composer_anchor") if hasattr(send_cfg, "get") else None
    if not anchor:
        return base
    try:
        W, H = float(win.width), float(win.height)
        if W <= 0 or H <= 0:
            return base
        # 2026-12-19 日志复盘：composer_anchor 的像素值是在 2392x1921@200% 的机器上量的
        # （左侧列表 598px = 300 逻辑像素×2），换到 1080p/125% 机器上整块偏到
        # 工具栏/发送按钮（好运气日志里输入框 OCR 读到「%口发送v」）。按当前窗口 DPI
        # 折算回当前物理像素；取不到 DPI 就按 96（k=0.5），也比直用大 2 倍的锚点准。
        try:
            from . import capture
            k = float(capture.window_dpi(win)) / 192.0
        except Exception:
            k = 0.5
        if not (0.25 <= k <= 4.0):
            k = 1.0

        def _px(key, default_px):
            return float(anchor[key]) * k if key in anchor else float(default_px)

        left = _px("left_px", base[0] * W)
        right = _px("right_px", (1.0 - base[2]) * W)
        top = _px("top_from_bottom_px", (1.0 - base[1]) * H)
        bottom = _px("bottom_from_bottom_px", (1.0 - base[3]) * H)
        x0, x1 = left / W, (W - right) / W
        y0, y1 = (H - top) / H, (H - bottom) / H
        if 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0:
            return (x0, y0, x1, y1)
    except Exception:
        pass
    return base


def _blob_from_img(img, region, zoom=1):
    """从已截好的整窗口图里裁一个区域识别，避免每次读取都重新截屏。

    默认原生分辨率（zoom=1）：VM 上 3 倍放大就是 9 倍像素量，是发送慢的
    主因；调用方读不到时再显式 zoom=3 放大重试。
    """
    from . import ocr
    from .capture import crop_ratio, upscale

    crop = crop_ratio(img, region)
    lines = ocr.recognize(upscale(crop, zoom) if zoom > 1 else crop)
    return "".join(ocr.normalize(l.text) for l in lines)


def composer_blob(cfg, win, zoom=1, region=None):
    """输入框首行的 OCR 文本。区域必须只盖住首行，否则会读到聊天消息。"""
    return _blob_from_img(_capture(win), region or composer_region(cfg, win), zoom)


def _widen_region(region):
    """给定的 composer 区域上下各放宽一点，专治输入文字整体偏移。"""
    x0, y0, x1, y1 = region
    return (x0, max(0.0, y0 - 0.06), x1, min(1.0, y1 + 0.03))


def _composer_wide_region(cfg, win):
    """配置区域上下各放宽一点，专治微信改版后输入文字整体偏移。"""
    return _widen_region(composer_region(cfg, win))


# 消息区串台特征：一旦 composer 裁切读到这些内容，说明区域压到了聊天记录，
# 不是输入框里的草稿，绝不能当成「输入框校验结果」（2026-11-22 21:21 VM 实机：
# 期望「今日秘境神界」，OCR 读到「你对boss累计伤害…」→ 误拒、秘境一直重试）。
_MESSAGE_LEAK_HINTS = (
    "累计伤害", "你对boss", "你对 boss", "造成伤害", "战斗胜利", "遭遇",
    "本场伤害", "攻击", "boss", "Boss", "BOSS", "剩余", "气血", "经验+",
    "阵营积分", "奋勇出击", "@sky", "@SKY",
)


def _looks_like_message(text):
    """OCR 结果是否明显来自聊天消息区（而非输入框草稿）。"""
    return bool(text) and any(h in text for h in _MESSAGE_LEAK_HINTS)


# 输入框区域串到工具栏/发送按钮的 OCR 特征（2026-12-19 日志复盘：好运气、飞龙在天2
# 在 1080p/高 DPI 机器上稳定读到「%口发送v」）。这类结果不是用户输入内容，要触发
# 放大/候选窄带重试，而不是直接被当成「输入错了」拒发。
_UI_CHROME_HINTS = (
    "发送", "语音输入", "按住说话", "长按说话", "表情", "截图", "聊天记录",
)


def _looks_like_ui_chrome(text):
    """OCR 结果是否来自发送按钮/工具栏一类的界面元素（而非输入框草稿）。"""
    return bool(text) and any(h in text for h in _UI_CHROME_HINTS)


def _probe_regions_of(region):
    """围绕某个 composer 区域生成上移/下移/底带三条候选。"""
    x0, y0, x1, y1 = region
    out = []
    for label, r in (
        ("up", (x0, max(0.0, y0 - 0.035), x1, min(1.0, y1 - 0.01))),
        ("down", (x0, min(0.99, y0 + 0.02), x1, min(1.0, y1 + 0.045))),
        ("lowband", (x0, min(0.99, y1 - 0.025), x1, min(1.0, y1 + 0.03))),
    ):
        if r[1] < r[3]:
            out.append((label, r))
    return out


def _composer_probe_regions(cfg, win):
    """输入框区域的多个候选，专治 VM 上窗口尺寸/布局漂移。

    顺序：上移一档 → 下移一档 → 只压输入行底部的一条窄带。
    messages.y1 与 composer.y0 相邻，消息刷屏时最后一条会顶进 composer 上沿；
    几条窄带里只要有一条读到期望文本就算粘贴成功。region=None 表示配置区。
    """
    if cfg is None:
        return []
    try:
        return _probe_regions_of(composer_region(cfg, win))
    except Exception:
        return []


def _placeholder(cfg):
    send_cfg = getattr(cfg, "send", None) or {}
    return send_cfg.get("composer_placeholder", "") if hasattr(send_cfg, "get") else ""


# 占位文案的 OCR 变体（2026-12-17 日志复盘）：空输入框会显示「长按鼠标语音输入」，
# OCR 常读成「怅按鼠标语音输入」这类近形字，只比对配置里那一条会把「空框」当成
# 有内容，于是每条指令都判「超时未确认」。命中这些关键词就按空框处理。
COMPOSER_PLACEHOLDER_HINTS = ("语音输入", "按住说话", "长按说话")


def composer_empty(cfg, win):
    # 空输入框会显示占位文案，不能当成"有内容"；Windows 版占位文案由配置给出
    from . import ocr

    ph = _placeholder(cfg)
    blob = composer_blob(cfg, win)
    if blob == "" or (bool(ph) and blob == ocr.normalize(ph)):
        return True
    return any(h in blob for h in COMPOSER_PLACEHOLDER_HINTS)


OCR_CONFUSIONS = {
    "市": "币",
    "巾": "币",
    "人": "入",
    "八": "入",
    "已": "己",
    "末": "未",
    "曰": "日",
    "士": "土",
    "干": "千",
    "爭": "争",  # Vision 把简体「争」读成异体「爭」（2026-11-21 实测，卡了整个下午的争霸）
}


def _canon(text):
    """把 Vision 常见的形近字误读折叠掉，再砍掉行尾光标噪声。"""
    s = "".join(OCR_CONFUSIONS.get(ch, ch) for ch in text)
    return s.rstrip("]|丨，。,. ")


def _canon_loose(text):
    """再折叠 OCR 高频漏读的分隔符（主要是 #）。

    2026-11-22 19:07 实机：输入框明明是「争霸#e」，OCR 读成「争霸e」，
    SequenceMatcher 只有 0.857，差一点到 0.9 → 误判 mismatch → 指令留在
    输入框里没发出去。粘贴内容由我们自己写入剪贴板，# 被 OCR 吞掉属于
    纯读数噪声，比对时忽略它，不影响真正错误的指令被拒。
    """
    return _canon(text).replace("#", "")


def _composer_click_candidates(cfg, win):
    """按优先级返回 (标签, OCR 区域, 点击 x/y 相对区域比例)。

    2026-11-24 另一台 VM：固定像素锚点（距底 316/211）来自高 DPI 机器，
    在 1080p VM 上整体偏到聊天区 —— 清空/注入都打不到输入框，日志里
    「实际""」或读到「【妖族】阵营」的聊天文本。这里仍优先用固定锚点
    （原机器已验证），失败后自动退回配置比例区域（0.855~0.945），
    两者都带自己的 OCR 候选区，不再让一台机器的坐标绑死所有机器。
    """
    out, seen = [], set()

    def add(label, region, ax, ay):
        key = tuple(round(float(v), 4) for v in region)
        if key not in seen:
            seen.add(key)
            out.append((label, region, float(ax), float(ay)))

    primary = composer_region(cfg, win)
    anchor = cfg.send.get("input_anchor") or {} if cfg is not None else {}
    ax = float(anchor.get("x_ratio", 0.5))
    ay = float(anchor.get("y_ratio", 0.35))
    add("pixel-anchor", primary, ax, ay)

    # 比例区域是固定像素方案之前的通用配置，在 1080p/默认缩放机器上更准。
    if cfg is not None:
        try:
            ratio = cfg.region("composer")
        except Exception:
            ratio = (0.260, 0.855, 0.950, 0.945)
        try:
            from . import capture
            fix = getattr(capture, "fit_region", None)
            if fix is not None:
                ratio = fix(cfg, "composer", ratio)
        except Exception:
            pass
        add("ratio-anchor", ratio, ax, 0.5)
        add("ratio-lower", (ratio[0], max(0.0, ratio[1] - 0.03),
                            ratio[2], min(1.0, ratio[3] + 0.02)), ax, 0.5)
    return out


# 输入框锚点自校准（2026-11-30）：窗口尺寸/DPI 一变就作废重测；稳态只把上次
# 成功的那个候选放最前，避免每条指令都把 pixel/ratio/ratio-lower 各试一遍。
_CAND_CACHE = {"key": None, "label": None}


def _cand_key(win):
    """窗口几何 + DPI：任一变化都意味着旧锚点可能失效。"""
    try:
        from . import capture

        dpi = capture.window_dpi(win)
    except Exception:
        dpi = 96
    return (int(round(float(win.width))), int(round(float(win.height))), int(dpi))


def _order_composer_candidates(cfg, win):
    cands = _composer_click_candidates(cfg, win)
    key = _cand_key(win)
    if _CAND_CACHE.get("key") != key:
        _CAND_CACHE["key"] = key
        _CAND_CACHE["label"] = None
    last = _CAND_CACHE.get("label")
    if last and len(cands) > 1:
        # sort 稳定：上次成功的候选提到最前，其余保持原顺序
        cands.sort(key=lambda c: 0 if c[0] == last else 1)
    return cands


def _remember_composer_candidate(win, label):
    _CAND_CACHE["key"] = _cand_key(win)
    _CAND_CACHE["label"] = label


def verify_typed(cfg, win, want, pre, tries=3, region=None):
    """返回 (ok, 实际文本, 判定方式)。

    Vision 对单个字母整段返回 0 条观测（放大、关语言校正都救不回来），
    所以短指令改用间接证据：粘贴前输入框是空的/只有占位文案，粘贴后读不到
    占位文案也读不到任何字 —— 只可能是那段无法识别的短文本。
    形近字（币/市、入/人…）误读走 canonical 折叠，不因 OCR 噪声误拒正确文本。

    2026-11-30 提速：同一轮只截一次图，严格区/加宽区/候选窄带都从这一张图
    裁；原生分辨率读不到才放大 3 倍重试。VM 上每条指令可少截 3~4 次屏。
    """
    import difflib

    from . import ocr

    ph = ocr.normalize(_placeholder(cfg))
    base_region = region if region is not None else composer_region(cfg, win)
    wide_region = _widen_region(base_region)
    probes = _probe_regions_of(base_region)
    last = ""
    for i in range(tries):
        img = _capture(win)
        got = _blob_from_img(img, base_region)
        if got == "" or _looks_like_ui_chrome(got):
            # 短指令/小字号在原生分辨率下可能整段漏读，放大一次再判；
            # 读到「发送」等工具栏字样同样说明首轮识别不可信，放大重来。
            zoomed = _blob_from_img(img, base_region, zoom=3)
            if zoomed:
                got = zoomed
        last = got
        cwant, cgot = _canon_loose(want), _canon_loose(got)
        if cgot == cwant:
            return True, got, "ocr"
        if len(want) <= SHORT_UNREADABLE_LEN and got == "" and pre in ("", ph):
            return True, got, "short-unreadable"
        if want and got and cwant.startswith(cgot) and len(cwant) - len(cgot) <= 2:
            # OCR 常漏读末尾 1~2 个字符（「升级#1」读成「升级#」）；粘贴内容是我们
            # 自己写的，前缀完全一致且只短在尾部 = 尾字符漏读，不是内容错
            return True, got, "prefix"
        if want and abs(len(cgot) - len(cwant)) <= 2:
            if difflib.SequenceMatcher(None, cwant, cgot).ratio() >= 0.9:
                return True, got, "similar"
        # 2026-11-22 19:26 Windows 实机：输入文字整体比 composer 区域高，
        # 严格裁切读到空串 → 中文指令全被误拒。宽区域只要包含期望文本就
        # 认定粘贴成功（粘贴内容由我们自己写入，不会凭空出现）。
        if want:
            wide = ""
            try:
                wide = _blob_from_img(img, wide_region)
                if cwant in _canon_loose(wide):
                    return True, wide, "wide"
            except Exception:
                pass
            # 2026-11-22 21:21 VM 实机：composer 上沿压到消息区，读到的整段是
            # boss 伤害播报（「你对boss累计伤害…」）而非输入框草稿。此时严格区和
            # 宽区都不含 want，但那不是「输入错了」，是区域串台。逐条候选窄带再找，
            # 任一含 want 即认定粘贴成功；都不含则按 mismatch 处理，绝不误放。
            if (_looks_like_message(got) or _looks_like_message(wide)
                    or _looks_like_ui_chrome(got) or _looks_like_ui_chrome(wide)):
                for _label, probe_region in probes:
                    try:
                        alt = _blob_from_img(img, probe_region)
                        if cwant in _canon_loose(alt):
                            return True, alt, "probe"
                    except Exception:
                        continue
        if i + 1 < tries:
            time.sleep(0.4)
    return False, last, "mismatch"


def focus_and_type(cfg, win, scale, text, raise_app=True):
    from . import ocr
    from .capture import rect_from_region, size_of

    if not activation_allowed():
        raise ActError("控制台已停止：不再把微信切到前台")
    if not ax_trusted():
        raise ActError(
            "「%s」没有辅助功能权限，点击/键盘事件发不出去："
            "系统设置 → 隐私与安全性 → 辅助功能 → 勾选该应用，然后完全退出重开" % _responsible_app_name())

    want = ocr.normalize(text)
    last_err = None

    # 2026-11-23 用户要求：默认 unicode 注入，不占用系统剪贴板。
    # 2026-11-24 另一台 VM 实测注入+固定锚点都落空：保留默认顺序，但校验失败
    # 时逐个尝试其他输入框锚点，最后才回退剪贴板粘贴（Clipboard 会还原用户剪贴板）。
    send_cfg = getattr(cfg, "send", None) or {}
    configured = str(send_cfg.get("input_mode", "inject")
                     if hasattr(send_cfg, "get") else "inject").lower()
    modes = [configured if configured in ("inject", "paste") else "inject"]
    for fallback in ("inject", "paste"):
        if fallback not in modes:
            modes.append(fallback)

    attempt = 0
    candidate_count = len(_order_composer_candidates(cfg, win))
    for ci in range(candidate_count):
        # 窗口位置/尺寸可能被用户动过，点击坐标必须基于最新状态
        if raise_app or attempt > 0:
            if not ensure_frontmost(win):
                raise ActError("微信窗口不在前台（你可能正在用电脑），已放弃操作")
            time.sleep(0.2)
        win, img, scale = snap(cfg, win)
        candidates = _order_composer_candidates(cfg, win)
        if ci >= len(candidates):
            break
        label, comp, ax, ay = candidates[ci]
        full_size = size_of(img)
        _, _, sub_w, sub_h = rect_from_region(comp, full_size)

        for mode in modes:
            attempt += 1
            click(*screen_point(win, scale, full_size, comp, ax * sub_w, ay * sub_h))
            time.sleep(0.25)

            pre = composer_blob(cfg, win, region=comp)
            clear_composer()

            if mode == "paste":
                with Clipboard() as cb:
                    cb.write(text)
                    cmd(KEY_V)
            else:
                inject_text(text)
            time.sleep(0.3)

            # 注入/粘贴没落进输入框、或残留草稿被拼接，都会在这里挡住：宁可不发
            ok, got, how = verify_typed(cfg, win, want, pre, tries=3, region=comp)
            if ok:
                _remember_composer_candidate(win, label)
                return {"composer": got, "verified": how, "win": win,
                        "attempts": attempt, "anchor": label, "input_mode": mode}
            fp = frontmost_pid()
            last_err = (
                "输入框校验失败：期望 %r，实际 %r（锚点=%s，输入方式=%s，"
                "前台进程 pid=%s，微信 pid=%s）"
                % (want, got, label, mode, fp, getattr(win, "pid", None))
            )
            if mode != modes[-1]:
                time.sleep(0.3)
    # 全部候选都没通过就清掉输入区，避免错误草稿被下一次误发
    try:
        clear_composer()
    except Exception:
        pass
    raise ActError(last_err)


def clear_composer():
    cmd(KEY_A)  # 清掉输入框里可能残留的草稿，避免拼接成错误指令
    time.sleep(0.15)
    key(KEY_DELETE)
    time.sleep(0.15)


def commit(cfg, win, scale):
    if frontmost_pid() != win.pid:
        # 2026-11-22 实机：输入框已经贴上指令，但 OCR/剪贴板还原期间焦点被
        # 别窗抢走，commit 直接抛错 → 消息留在输入框里"看起来一直不发"。
        # 发送前再抢一次前台；仍失败才放弃，绝不盲发到别的窗口。
        # act.ensure_frontmost 返回 bool（元组是 capture.ensure_frontmost 的约定），
        # 2026-11-30 实机 TypeError：cannot unpack non-iterable bool object —— 每次
        # 焦点被抢走走到这条重抢分支，秘境/调度整条线程直接被异常带走。
        ok = ensure_frontmost(win)
        time.sleep(0.2)
        if not ok or frontmost_pid() != win.pid:
            raise ActError("发送前微信窗口不在前台，已放弃操作")
    via = cfg.send.get("via", "enter")
    if via == "button":
        label = cfg.send.get("button_text", "发送")
        win, _, scale = snap(cfg, win)
        hit = _find_button(win, scale, label)
        if hit is None:
            raise ActError("找不到 %r 按钮，且 via=button" % label)
        click(*hit)
    else:
        press_return()


def _restore_pointer_enabled(cfg):
    send_cfg = getattr(cfg, "send", None) or {}
    return bool(send_cfg.get("restore_pointer", True)) if hasattr(send_cfg, "get") else True


def type_into_composer(cfg, win, scale, text, raise_app=True):
    # 脚本每次 click 都会把光标强制移到输入框；事务结束把原位还给用户，
    # 并在 finally 里复位所有按下态（含 focus_and_type 抛 ActError 的路径）。
    saved = pointer_location() if _restore_pointer_enabled(cfg) else None
    t0 = time.perf_counter()
    try:
        info = focus_and_type(cfg, win, scale, text, raise_app)
        commit(cfg, info["win"], scale)
        if os.environ.get("WXMACRO_TIMING") == "1":
            print("[timing] type_into_composer %r attempts=%d %.0fms"
                  % (text[:12], info.get("attempts", 0),
                     (time.perf_counter() - t0) * 1000))
        return info
    finally:
        release_all()
        restore_pointer(saved)


def draft_probe(cfg, win, scale, probe):
    """只输入不发送：验证点击、粘贴、清空是否真的生效。"""
    saved = pointer_location() if _restore_pointer_enabled(cfg) else None
    try:
        info = focus_and_type(cfg, win, scale, probe)
        clear_composer()
        after = composer_blob(cfg, win)
        return {
            "probe": probe,
            "verified": info["verified"],
            "composer_before": info["composer"],
            "cleared": composer_empty(cfg, win),
            "composer_after": after,
        }
    finally:
        release_all()
        restore_pointer(saved)


def _capture(win):
    from .capture import capture

    return capture(win)


SEND_BUTTON_REGION = (0.60, 0.90, 1.0, 1.0)


def _find_button(win, scale, label, region=SEND_BUTTON_REGION):
    from . import ocr
    from .capture import crop_ratio, size_of

    full = _capture(win)
    full_size = size_of(full)
    for line in ocr.recognize(crop_ratio(full, region)):
        if ocr.normalize(label) in ocr.normalize(line.text):
            sx, sy = line.center
            return screen_point(win, scale, full_size, region, sx, sy)
    return None


def confirm_sent(cfg, win, scale, text, timeout=None, pasted=False):
    """回执确认：输入框必须回到空态（只有发送出去才会这样），且 outgoing 区内容变化。

    pasted=True：调用方已经验证过「粘贴进输入框的就是这条指令」（type_into_composer
    的 verified）。2026-12-17 日志复盘发现同一指令反复发（财富/状态/技能）时，
    outgoing 区内容不变 → 永远判不了发送成功，两台 VM 一天约一半的指令都记成
    「超时未确认」，六界应援也因此不入库。粘贴已验证 + 输入框已空 = 已发出。
    """
    from . import ocr

    timeout = float(timeout if timeout is not None else cfg.send.get("confirm_timeout_sec", 6))
    deadline = time.time() + timeout
    t0 = time.perf_counter()
    before = _outgoing_blob(cfg, win)
    want = ocr.normalize(text)
    attempts = 0
    after = before

    def _done(res):
        if os.environ.get("WXMACRO_TIMING") == "1":
            print("[timing] confirm_sent ok=%s attempts=%d %.0fms"
                  % (res.get("ok"), res.get("attempts", 0),
                     (time.perf_counter() - t0) * 1000))
        return res

    while time.time() < deadline:
        attempts += 1
        after = _outgoing_blob(cfg, win)
        changed = after != before
        if composer_empty(cfg, win) and (changed or pasted):
            return _done({"ok": True, "matched_text": bool(want) and want in after, "attempts": attempts})
        time.sleep(0.4)
    # 2026-11-28（两台 VM 实测）：outgoing 区在某些窗口尺寸/缩放下整段 OCR
    # 读成空串，before/after 都是 ""，`changed` 永远 False → 每条指令都判
    # 「超时未确认」。这会让六界应援永远 confirm=false：押注不入库、判不了
    # 输赢、zhengba_halt 也解不掉，最终「争霸任务一条都不做」。
    # 兜底：outgoing 区完全读不出内容时，只认「输入框已被清空」——只有真的
    # 发出去了输入框才会空，点空/失焦时文字还在框里，不会误判。
    if composer_empty(cfg, win) and (pasted or (not before and not after)):
        return _done({"ok": True, "matched_text": False, "attempts": attempts,
                      "note": "outgoing 区读不出内容，按输入框已清空确认发送"})
    return _done({
        "ok": False,
        "matched_text": False,
        "attempts": attempts,
        "composer": composer_blob(cfg, win),
        "note": "超时未确认，请人工核对",
    })


def _outgoing_blob(cfg, win):
    from . import ocr
    from .capture import crop_ratio

    region = cfg.region("outgoing") if "outgoing" in cfg.regions else cfg.region("messages")
    lines = ocr.recognize(crop_ratio(_capture(win), region))
    return "".join(ocr.normalize(l.text) for l in lines)


# 进程正常退出抬键兜底；看门狗 import 时启动，独立线程不受调度卡死影响。
atexit.register(release_all)
start_input_watchdog()
