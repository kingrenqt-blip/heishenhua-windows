"""Windows 独立版：窗口枚举 / 截图 / 比例坐标换算。

与 Mac 版 capture.py 的公开接口（函数名、签名、返回值语义、异常类名）逐字对齐，
上层 scheduler / safety / mission / webui 因此可以原样复用。差异：
  - 用 ctypes 调 user32 枚举/还原/置位窗口，不依赖 pyobjc；
  - 截图返回 PIL.Image（Mac 版返回 CGImage），crop/upscale/to_png 都走 Pillow；
  - Windows 没有屏幕录制授权模型，权限类保留作接口占位。
所有 ctypes.windll 访问都在函数内惰性进行，模块在 macOS 上也能安全 import。
"""
import ctypes
import io
import os
import time
from ctypes import wintypes


class WindowNotFound(Exception):
    pass


class PermissionLikelyMissing(Exception):
    pass


class CaptureError(Exception):
    pass


class Window:
    def __init__(self, wid, pid, title, x, y, width, height):
        self.id = wid
        self.pid = pid
        self.title = title
        self.x = x
        self.y = y
        self.width = width
        self.height = height

    def __repr__(self):
        return "Window(id=%s title=%r rect=(%g,%g,%g,%g))" % (
            self.id,
            self.title,
            self.x,
            self.y,
            self.width,
            self.height,
        )


SW_RESTORE = 9
WNDENUMPROC = None  # 惰性构造：WINFUNCTYPE 在 macOS 上也能用，但没必要在导入期做


def _user32():
    """仅在 Windows 上调用；macOS 上导入本模块不会触发。"""
    return ctypes.windll.user32


def _warm_pyobjc_lazy():
    """Mac 版用来预热 pyobjc 惰性符号表；Windows 版无需预热，保留同名接口。"""
    return None


_DPI_DONE = False


def _dpi_aware():
    try:
        _user32().SetProcessDPIAware()
        return True
    except Exception:
        return False


def _ensure_dpi():
    """进程级只调一次：GetWindowRect 与 ImageGrab 必须落在同一个 DPI 坐标系。

    运行时（webui / 调度）以前只有 doctor 调过 _dpi_aware，缩放 125%/150% 的
    Windows 上窗口逻辑坐标与屏幕物理像素不一致，截出来的 title 区域会整体偏移。
    """
    global _DPI_DONE
    if not _DPI_DONE:
        _DPI_DONE = True
        _dpi_aware()
    return _DPI_DONE


def _foreground_pid():
    """当前前台窗口的 pid（Windows 前台锁定下，SetForegroundWindow 常被拒，
    判定「微信是否已在前台」必须看 pid 而不是 hwnd：微信置前后前台窗口常是
    它的子窗口/临时输入框，hwnd != win.id，但 pid 一定相同）。
    """
    u = _user32()
    hwnd = int(u.GetForegroundWindow() or 0)
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _activation_allowed():
    """控制台点过「停止」后不再抢前台；这里惰性引用 act，避免循环导入。"""
    try:
        from . import act

        return act.activation_allowed()
    except Exception:
        return True


def ensure_frontmost(win, tries=2):
    """尽力把微信置到前台，返回 (是否成功, 说明)。

    判定标准：前台窗口的 **pid == win.pid**，不是 hwnd 相等。2026-11-22 实机
    截图里报错明明写着「前台 pid=12296，微信 pid=12296」，旧逻辑却因前台
    hwnd 是微信子窗口、不等于主窗口 id 而误判「未置前」，进而抛 CaptureError
    让 run_loop 外层 except 直接 return，整条调度线程退出 → 之后一条都不发。

    Windows 前台锁定：后台进程直接调 SetForegroundWindow 会被系统忽略。这里
    用 AttachThreadInput 临时挂到前台线程输入队列再置前，成功率远高于裸调用；
    仍失败也不抛异常（由 capture() 尽力截图 + 会话校验兜底），绝不能带走调度。
    Mac 版按窗口 ID 抓图不受遮挡影响，所以这段只放在 Windows 平台模块里。
    """
    if not _activation_allowed():
        return False, "控制台已停止：不把微信置前"
    _ensure_dpi()
    u = _user32()
    try:
        target_pid = int(win.pid)
        if _foreground_pid() == target_pid:
            return True, "微信 pid=%s 已在前台" % target_pid
        hwnd = wintypes.HWND(int(win.id))
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.3)
        # 前台锁定绕过：把本线程临时附加到前台线程的输入队列，这样
        # SetForegroundWindow 才会生效；用完必须 detach，否则线程输入串行化。
        user32_thread = None
        cur_thread = None
        attached = False
        try:
            fg = int(u.GetForegroundWindow() or 0)
            if fg:
                cur_thread = ctypes.windll.kernel32.GetCurrentThreadId()
                user32_thread = u.GetWindowThreadProcessId(wintypes.HWND(fg), None)
                if user32_thread and cur_thread and user32_thread != cur_thread:
                    attached = bool(u.AttachThreadInput(cur_thread, user32_thread, True))
            for _ in range(max(1, tries)):
                u.BringWindowToTop(hwnd)
                u.SetForegroundWindow(hwnd)
                u.SetActiveWindow(hwnd)
                time.sleep(0.4)
                if _foreground_pid() == target_pid:
                    return True, "微信 pid=%s 已置前" % target_pid
        finally:
            if attached:
                try:
                    u.AttachThreadInput(cur_thread, user32_thread, False)
                except Exception:
                    pass
        return False, "微信 pid=%s 未能置前（当前前台 pid=%s）" % (
            target_pid, _foreground_pid())
    except Exception as exc:
        # 置前失败是「可降级」事件：capture() 会尽力截图、会话校验再兜底。
        return False, "置前失败：%s" % exc


def owner_aliases(cfg):
    owner = cfg.window.get("owner", "微信")
    if isinstance(owner, str):
        owner = [owner]
    aliases = [str(o) for o in owner]
    # Windows 微信窗口标题随系统语言，中英文都认；主窗口类名也做兜底
    for extra in ("微信", "WeChat", "WeChatMainWndForPC"):
        if not any(extra.lower() in a.lower() for a in aliases):
            aliases.append(extra)
    return aliases


def _query(include_minimized=False):
    """列出顶层窗口。返回 dict 列表（字段与 Mac 版 _matches 的输入等价）。"""
    # 窗口枚举前就固定 DPI 坐标系，否则 find_window 拿到的矩形与 ImageGrab
    # 的物理像素不是同一套坐标（缩放 125%/150% 时 title 区域整体偏移）。
    _ensure_dpi()
    user32 = _user32()
    global WNDENUMPROC
    if WNDENUMPROC is None:
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    rows = []

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        minimized = bool(user32.IsIconic(hwnd))
        if minimized and not include_minimized:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w <= 0 or h <= 0:
            return True
        rows.append({
            "hwnd": hwnd, "pid": int(pid.value), "title": title,
            "class": cls.value or "", "minimized": minimized,
            "x": float(rect.left), "y": float(rect.top),
            "w": float(w), "h": float(h),
        })
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return rows


def _matches(info, aliases):
    out = []
    for w in info:
        title = str(w.get("title", ""))
        cls = str(w.get("class", ""))
        haystack = (title + " " + cls).lower()
        if not any(str(a).lower() in haystack for a in aliases):
            continue
        # 登录窗口不是聊天主窗口（2026-12-19 复盘）：标题同样叫「微信」，
        # 混进候选会被 find_window 当主窗口返回，所有任务对着登录窗空转。
        if "login" in cls.lower():
            continue
        if w["w"] < 320 or w["h"] < 240:
            continue
        out.append(Window(int(w["hwnd"]), int(w["pid"]), title,
                          w["x"], w["y"], w["w"], w["h"]))
    return out


def enumerate_windows(aliases):
    """返回 (在屏窗口总数, 匹配到的候选窗口)。"""
    info = _query(include_minimized=False)
    return len(info), _matches(info, aliases)


def system_window_total():
    """全量窗口数（含最小化），用于判断是不是窗口枚举整体失败。"""
    return len(_query(include_minimized=True))


def find_offscreen_twin(aliases):
    """被最小化/隐藏的微信窗口。"""
    hidden_all = _matches(_query(include_minimized=True), aliases)
    visible_ids = {w.id for w in enumerate_windows(aliases)[1]}
    hidden = [w for w in hidden_all if w.id not in visible_ids]
    return max(hidden, key=lambda w: w.width * w.height) if hidden else None


def find_window(cfg):
    aliases = owner_aliases(cfg)
    total, wins = enumerate_windows(aliases)
    if not wins:
        all_total = system_window_total()
        if all_total < 8:
            raise PermissionLikelyMissing(
                "只枚举到 %d 个窗口，通常是进程没有桌面会话权限（服务/计划任务里跑），"
                "请在已登录的桌面会话中启动。" % all_total
            )
        hidden = find_offscreen_twin(aliases)
        if hidden is not None:
            raise WindowNotFound(
                "微信窗口 hwnd=%s (%gx%g) 已最小化或不在屏幕上，"
                "此时按屏幕坐标截图会截到别的窗口，已拒绝操作。" % (hidden.id, hidden.width, hidden.height)
            )
        raise WindowNotFound(
            "在 %d 个在屏窗口 / 全量 %d 个窗口里都没找到 %s：微信可能没登录。"
            % (total, all_total, "/".join(aliases))
        )
    hint = cfg.window.get("title_hint")
    for w in wins:
        if hint and hint in w.title:
            return w
    return max(wins, key=lambda w: w.width * w.height)


def timing_on():
    """设 WXMACRO_TIMING=1 时打印每步耗时（排查 VM 发消息慢用，默认关闭）。"""
    return os.environ.get("WXMACRO_TIMING") == "1"


def capture(win):
    """截取窗口矩形。Windows 版用 ImageGrab，返回 PIL.Image。

    ImageGrab 抓的是屏幕坐标矩形，不像 Mac 版按窗口 ID 抓图，所以 capture 内部
    会尽力把微信置前；但【置前失败绝不抛异常】——2026-11-22 实机：置前误判后
    raise CaptureError 被 run_loop 外层 except 捕获并 return，整条调度线程退出，
    之后所有任务都不再发消息。置前失败时仍照常截图，由上层会话校验
    verify_target 安全拒绝（一条指令都不会发出），下一 tick 再试即可自恢复。
    """
    timing = timing_on()
    t0 = time.perf_counter()
    ok, msg = ensure_frontmost(win)
    if timing:
        front_ms = (time.perf_counter() - t0) * 1000
    if not ok:
        # 只记录、不中断：让会话校验去判断截图内容对不对，绝不 kill 调度线程。
        print("[capture] 置前未成功：%s；仍尝试截图，由会话校验兜底" % msg)
    try:
        from PIL import ImageGrab
    except ImportError as exc:
        raise CaptureError("缺少 Pillow，请执行 pip install -r requirements.txt：%s" % exc)
    bbox = (int(win.x), int(win.y), int(win.x + win.width), int(win.y + win.height))
    t1 = time.perf_counter()
    try:
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
    except Exception as exc:
        raise CaptureError("截图失败：%s" % exc)
    if img is None:
        raise CaptureError("截图返回空，通常是桌面会话不可用或窗口被遮挡。")
    grab_ms = (time.perf_counter() - t1) * 1000
    out = img.convert("RGB")
    if timing:
        print("[timing] capture %dx%d grab=%.0fms front=%.0fms total=%.0fms"
              % (out.width, out.height, grab_ms, front_ms,
                 (time.perf_counter() - t0) * 1000))
    return out


def size_of(img):
    return img.size


def rect_from_region(region, img_size):
    """比例区域 -> 像素 (offset_x, offset_y, width, height)，原点在图像左上角。"""
    w, h = img_size
    x0, y0, x1, y1 = region
    return (
        max(0, int(x0 * w)),
        max(0, int(y0 * h)),
        max(1, int((x1 - x0) * w)),
        max(1, int((y1 - y0) * h)),
    )


def crop_ratio(img, region):
    """按比例裁剪，region = (x0,y0,x1,y1)，原点在图像左上角。"""
    x, y, w, h = rect_from_region(region, size_of(img))
    sub = img.crop((x, y, x + w, y + h))
    if sub is None:
        raise CaptureError("裁剪区域非法: %r" % (region,))
    return sub


# 会话标题（群名）可能落在的位置。微信 4.x 的聊天头部比 3.x/Mac 高，且群名
# 有时居中、有时偏左，配置里那一条 0.055 常常只截到窗口边框 → OCR 全空 →
# verify_target 拒绝所有任务。这里按「从紧到松」列几条，第一条命中就停。
# ⚠️ x0 一律明显大于左侧会话列表宽度（4.x 约 0.27~0.30）：列表里也有群名，
#    截进去就可能把「当前会话不是目标群」误判成通过，那才是真发错群。
#    所以越宽松的区域 x0 越往右缩，宁可读不到也不误放。
TITLE_PROBES = (
    ("config", None),                        # 配置 regions.title（doctor 量过的）
    ("tall", (0.300, 0.000, 0.950, 0.110)),  # 4.x 聊天头部更高的样子
    ("wide", (0.350, 0.000, 1.000, 0.160)),  # 带系统标题栏 / 多标签条
    ("right", (0.400, 0.000, 0.980, 0.120)),  # 群名偏右时
)


def title_probe_regions(cfg):
    """校验会话归属时依次尝试的区域 [(标签, rect)]，第一个命中白名单即通过。"""
    out, seen = [], set()
    for label, rect in TITLE_PROBES:
        rect = cfg.region("title") if rect is None else rect
        key = tuple(round(float(x), 3) for x in rect)
        if key in seen:
            continue
        seen.add(key)
        out.append((label, rect))
    return out


def title_crops(img, cfg):
    """给 safety.verify_target 的候选图列表（顺序 = title_probe_regions）。"""
    return [crop_ratio(img, rect) for _label, rect in title_probe_regions(cfg)]


def upscale(img, factor=3):
    """短指令输入后 OCR 容易整段漏读，放大后再识别。"""
    from PIL import Image

    w, h = size_of(img)
    return img.resize((int(w * factor), int(h * factor)), Image.LANCZOS)


def to_png(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def save_png(img, path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(to_png(img))
    return path


def pixel_scale(win, img):
    """DPI 缩放后截图像素与窗口逻辑尺寸的比例。"""
    w, _ = size_of(img)
    return w / float(win.width) if win.width else 1.0


def window_dpi(win):
    """窗口所在显示器的 DPI（96 = 100%）；取不到就按 96。

    输入框锚点自校准用它当缓存 key：窗口在两个缩放比不同的显示器间拖动时，
    固定像素锚点会失效，必须重测。
    """
    try:
        u = _user32()
        fn = getattr(u, "GetDpiForWindow", None)
        if fn is not None:
            dpi = int(fn(wintypes.HWND(int(win.id))))
            if dpi > 0:
                return dpi
    except Exception:
        pass
    return 96


def reveal_window(aliases):
    """把微信从最小化/后台拉回前台（Windows 版，与 Mac 同名接口）。

    2026-12-07 用户要求：微信最小化时机器人要自己切回来，不要干等。
    调度在 find_window 失败时先调本函数快速还原，再退回 restore_via_dock。
    """
    if not _activation_allowed():
        return False, "控制台已停止：不把微信切回前台"
    info = _matches(_query(include_minimized=True), aliases)
    target = next((w for w in info if w.title), None) or (info[0] if info else None)
    if target is None:
        return False, "没找到微信窗口"
    try:
        user32 = _user32()
        hwnd = wintypes.HWND(target.id)
        restored = bool(user32.IsIconic(hwnd))
        if restored:
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.3)
        ok, msg = ensure_frontmost(target)
        if not ok:
            # 2026-12-19 复盘：旧逻辑丢弃 ok 恒返回 True，日志写「ok:true 已置前」
            # 实际窗口停在后台/已退出登录，误导排查
            return False, "找到 %r 但未能置前：%s" % (target.title or target.id, msg)
        return True, "已%s并激活 %r" % ("还原" if restored else "置前", target.title or target.id)
    except Exception as exc:
        return False, "激活窗口失败：%s" % exc


def restore_via_dock(aliases):
    """Windows 版：还原最小化的微信窗口（保留 Mac 版同名接口）。"""
    if not _activation_allowed():
        return False, "控制台已停止：不把微信切回前台"
    info = _matches(_query(include_minimized=True), aliases)
    target = next((w for w in info if w.title), None) or (info[0] if info else None)
    if target is None:
        return False, "没找到微信窗口，无法还原"
    try:
        user32 = _user32()
        user32.ShowWindow(wintypes.HWND(target.id), SW_RESTORE)
        user32.SetForegroundWindow(wintypes.HWND(target.id))
        time.sleep(0.3)
        return True, "已还原 %r" % target.title
    except Exception as exc:
        return False, "还原窗口失败：%s" % exc


def pin_window(win, rect):
    """把窗口挪到固定位置尺寸；失败不致命。"""
    if not rect:
        return False, "未配置 pin_rect（Windows 版默认不动窗口）"
    try:
        _user32().MoveWindow(
            wintypes.HWND(win.id),
            int(rect["x"]), int(rect["y"]),
            int(rect["width"]), int(rect["height"]), True,
        )
        return True, "已把窗口固定到 %r" % (rect,)
    except Exception as exc:
        return False, "设置窗口位置失败：%s" % exc


def _size(value):
    """保留 Mac 版同名辅助函数（Windows 版不需要 AXValue）。"""
    return float(value[0]), float(value[1])
