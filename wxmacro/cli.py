import argparse
import json
import os
import platform
import sys

from . import act, capture, ocr, safety, scheduler
from .config import Config, ConfigError


def _emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


class _Tee:
    """控制台和 txt 同时写：doctor/send 的输出（含 [timing] 行）直接落盘回传。"""

    def __init__(self, stream, fh):
        self.stream = stream
        self.fh = fh

    def write(self, s):
        self.stream.write(s)
        self.fh.write(s)
        return len(s)

    def flush(self):
        self.stream.flush()
        self.fh.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _load(args):
    return Config.load(os.path.abspath(args.config))


def responsible_app():
    """Windows 版没有 macOS 的「授权给宿主 App」模型，直接报告当前进程。"""
    return {"pid": os.getpid(), "name": "python.exe", "bundle": None}


def cmd_doctor(args):
    cfg = _load(args)
    report = {"platform": platform.platform(), "python": sys.version.split()[0]}

    # rapidocr-onnxruntime 只发到 Python 3.12：3.13+ 装不上 OCR 后端，
    # 症状是 pip 报 "No matching distribution"，这里提前点明，别让用户去查网络。
    if sys.version_info >= (3, 13):
        report["python_warning"] = (
            "Python %s 太新：rapidocr-onnxruntime 没有 3.13+ 的 wheel，OCR 后端装不上。"
            "请安装 Python 3.12 后删掉 .venv 再跑 start.bat（它会自动挑 3.9~3.12）。"
            % sys.version.split()[0]
        )

    if args.ask:
        report["ask_note"] = (
            "Windows 没有屏幕录制/辅助功能授权弹窗；请确认微信窗口可见、"
            "以普通权限运行（不要右键「以管理员身份运行」，UIPI 会拦输入）。"
        )

    try:
        report["dpi_aware"] = bool(capture._dpi_aware())
    except Exception as exc:
        report["dpi_aware"] = "unknown: %s" % exc
    report["screen_recording"] = True  # Windows 无需此授权
    report["accessibility"] = True
    try:
        import rapidocr_onnxruntime  # noqa: F401

        report["ocr_backend"] = "rapidocr_onnxruntime"
    except ImportError:
        try:
            import pytesseract  # noqa: F401

            report["ocr_backend"] = "pytesseract"
        except ImportError:
            report["ocr_backend"] = "未安装（pip install -r requirements.txt，需 Python 3.9~3.12）"

    aliases = capture.owner_aliases(cfg)
    total, wins = capture.enumerate_windows(aliases)
    report["windows_visible_total"] = total
    report["windows_all_total"] = capture.system_window_total()
    report["wechat_candidates"] = [repr(w) for w in wins]

    try:
        win = capture.find_window(cfg)
        report["window"] = repr(win)
        img = capture.capture(win)
        w, h = capture.size_of(img)
        report["capture"] = {"pixels": "%dx%d" % (w, h), "scale": capture.pixel_scale(win, img)}
        report["foreground"] = capture.ensure_frontmost(win)[1]
        report["title_region_pixels"] = list(capture.rect_from_region(cfg.region("title"), (w, h)))
        full = ocr.recognize(img)
        report["ocr_lines_full"] = len(full)
        report["ocr_sample"] = [repr(l) for l in full[:8]]
        # 微信 4.x 的群名条位置不固定，逐个候选区域都读一遍：既能看到哪个能读，
        # 也能直接给出「把 regions.title 改成什么」的建议，免得反复试比例。
        probes = []
        for (label, rect), crop in zip(capture.title_probe_regions(cfg),
                                       capture.title_crops(img, cfg)):
            lines = ocr.recognize(crop)
            probes.append({
                "probe": label,
                "rect": [round(float(x), 3) for x in rect],
                "pixels": list(capture.rect_from_region(rect, (w, h))),
                "lines": [repr(l) for l in lines],
                "text": "".join(ocr.normalize(l.text) for l in lines),
            })
        report["title_probes"] = probes
        report["title_lines"] = probes[0]["lines"]
        try:
            report["target_check"] = safety.verify_target(cfg, capture.title_crops(img, cfg))
        except safety.GuardError as exc:
            report["target_check"] = {"refused": str(exc)}
        if report["ocr_lines_full"] == 0:
            report["hint"] = "截图成功但识别到 0 行：检查 OCR 后端是否装好，并确认 regions 比例覆盖到聊天文字。"
        needles = [ocr.normalize(n) for n in (cfg.target.get("title_contains") or [])]
        hit = next((p for p in probes
                    if p["text"] and any(n in p["text"] for n in needles)), None)
        if hit and hit["probe"] != "config":
            x0, y0, x1, y1 = hit["rect"]
            report["title_suggestion"] = (
                "群名在 %r 区域能读到（%r）。把 windows/config.yaml 的 regions.title 改成 "
                "{x0: %.3f, y0: %.3f, x1: %.3f, y1: %.3f} 最稳；不改也能跑，脚本会自动按顺序试。"
                % (hit["probe"], hit["text"], x0, y0, x1, y1)
            )
        elif not probes[0]["lines"]:
            report["title_hint"] = (
                "配置的 title 区域 0 行，备用区域也没读到群名：先确认微信窗口在前台、"
                "当前会话就是目标群（脚本不会自己切群）。若 ocr_sample 有字、"
                "而 title_probes 全空，说明群名条更靠下，把 regions.title 的 y1 调到 0.12~0.16 再试。"
            )
    except capture.PermissionLikelyMissing as exc:
        report["blocked"] = str(exc)
    except capture.WindowNotFound as exc:
        report["blocked"] = str(exc)

    need = []
    report["grant_target"] = responsible_app()
    if str(report.get("ocr_backend", "")).startswith("未安装"):
        need.append("安装中文 OCR 后端：pip install -r requirements.txt（需 Python 3.9~3.12）")
    if "capture" not in report:
        need.append("确认微信已登录、窗口可见且未最小化；按 doctor 输出的截图重新量取 regions")
    if need:
        report["grant_steps"] = need
        report["grant_note"] = (
            "Windows 版不依赖屏幕录制/辅助功能授权；用普通权限启动，"
            "管理员身份运行会因 UIPI 导致输入被静默丢弃。"
        )
    _emit(report)


def cmd_snap(args):
    cfg = _load(args)
    win, img, scale = scheduler.prepare(cfg, None, pin=args.pin)
    out = args.out or os.path.join(cfg.state_dir, "snap.png")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    capture.save_png(img, out)
    _emit({"shot": out, "window": repr(win), "scale": scale})


def cmd_ocr(args):
    cfg = _load(args)
    win = capture.find_window(cfg)
    img = capture.capture(win)
    region = cfg.region(args.region) if args.region else (0, 0, 1, 1)
    lines = ocr.recognize(capture.crop_ratio(img, region))
    _emit({"region": args.region or "full", "count": len(lines), "lines": [repr(l) for l in lines]})


def cmd_verify(args):
    cfg = _load(args)
    win = capture.find_window(cfg)
    img = capture.capture(win)
    try:
        _emit({"ok": True, **safety.verify_target(cfg, capture.title_crops(img, cfg))})
    except safety.GuardError as exc:
        _emit({"ok": False, "why": str(exc)})
        sys.exit(2)


def cmd_draft(args):
    cfg = _load(args)
    win, img, scale = scheduler.prepare(cfg, None)
    _emit(act.draft_probe(cfg, win, scale, args.probe))


def cmd_send(args):
    cfg = _load(args)
    state = safety.State(cfg)
    task = {"name": args.task or "manual", "command": args.text}
    if args.task:
        found = next((t for t in cfg.tasks if t["name"] == args.task), None)
        if not found:
            raise ConfigError("配置里没有任务 %s" % args.task)
        task = found
    out = scheduler.execute_task(cfg, state, task, execute=args.execute, reason="manual")
    _emit(out)
    if out["status"] in ("refused", "halted", "failed"):
        sys.exit(2)


def cmd_plan(args):
    cfg = _load(args)
    state = safety.State(cfg)
    rows = []
    for task in scheduler.effective_tasks(cfg, state):
        due, reason = state.due(task, cfg)
        rows.append(
            {
                "task": task["name"],
                "command": task["command"],
                "enabled": task.get("enabled", True),
                "due": due,
                "why": reason,
                "last_fire": state.last_fire(task["name"]),
                "interval": task.get("interval_sec"),
                "at": task.get("at"),
            }
        )
    _emit({"sent_today": state.sent_today(), "quiet_now": safety.in_quiet_hours(cfg), "tasks": rows})


def cmd_run(args):
    cfg = _load(args)
    state = safety.State(cfg)
    if not args.execute:
        print("dry-run：只识别和计划，不会点击。加 --execute 才会真的发消息。")
    scheduler.run_loop(cfg, state, args.execute, once=args.once, tick_sec=args.tick)


def cmd_web(args):
    from . import webui

    cfg = _load(args)
    webui.serve(cfg, port=args.port, open_browser=not args.no_browser)


def build_parser():
    p = argparse.ArgumentParser(prog="wxmacro", description="Mac 微信指令自动化（OCR 采集 + 事件注入）")
    p.add_argument("-c", "--config", default=os.path.join(os.getcwd(), "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)

    doc = sub.add_parser("doctor", help="权限、窗口、截图、识别自检")
    doc.add_argument("--ask", action="store_true", help="触发屏幕录制系统授权弹窗")
    doc.add_argument("--out", nargs="?", const="doctor.txt", default=None,
                     help="同时把输出（含 [timing] 计时行）写入 txt，默认 doctor.txt")
    doc.set_defaults(func=cmd_doctor)

    snap = sub.add_parser("snap", help="存一张当前窗口截图")
    snap.add_argument("--out")
    snap.add_argument("--pin", action="store_true", help="按配置固定窗口位置尺寸")
    snap.set_defaults(func=cmd_snap)

    oc = sub.add_parser("ocr", help="打印识别到的文本行和坐标")
    oc.add_argument("--region", choices=sorted(set(["title", "messages", "composer", "outgoing"])))
    oc.set_defaults(func=cmd_ocr)

    sub.add_parser("verify", help="只做发送前的会话归属校验").set_defaults(func=cmd_verify)

    dr = sub.add_parser("draft", help="只输入不发送，验证点击/粘贴/清空是否生效")
    dr.add_argument("--probe", default="宏自检")
    dr.set_defaults(func=cmd_draft)

    sd = sub.add_parser("send", help="发一条指令，默认 dry-run")
    sd.add_argument("--task")
    sd.add_argument("--text")
    sd.add_argument("--execute", action="store_true")
    sd.add_argument("--out", nargs="?", const="send.txt", default=None,
                    help="同时把输出（含 [timing] 计时行）写入 txt，默认 send.txt")
    sd.set_defaults(func=cmd_send)

    sub.add_parser("plan", help="打印每个任务是否到期").set_defaults(func=cmd_plan)

    rn = sub.add_parser("run", help="调度循环")
    rn.add_argument("--execute", action="store_true")
    rn.add_argument("--once", action="store_true")
    rn.add_argument("--tick", type=int, default=20)
    rn.set_defaults(func=cmd_run)

    web = sub.add_parser("web", help="网页控制台：启动定时循环（自动带起秘境）")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--no-browser", action="store_true")
    web.set_defaults(func=cmd_web)
    return p


def _open_out(out):
    """打开落盘文件；指定位置写不了（共享目录只读等）就退回当前目录。

    写文件失败绝不能影响自检本身：doctor 的价值是拿到数据，退化成只打印也比
    直接抛异常好。返回 (fh, 实际路径)，都失败返回 (None, "")。
    """
    cands = [out]
    fallback = os.path.join(os.getcwd(), os.path.basename(out))
    if os.path.abspath(fallback) != os.path.abspath(out):
        cands.append(fallback)
    last = None
    for cand in cands:
        try:
            path = os.path.abspath(cand)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            return open(path, "w", encoding="utf-8"), path
        except OSError as exc:
            last = exc
    print("[warn] 输出文件写不了（%s），本次只打印到控制台" % last)
    return None, ""


def main(argv=None):
    args = build_parser().parse_args(argv)
    out = getattr(args, "out", None)
    old, fh, path = sys.stdout, None, ""
    if out:
        fh, path = _open_out(out)
        if fh is not None:
            sys.stdout = _Tee(old, fh)
    rc = 0
    try:
        args.func(args)
    except (
        ConfigError,
        capture.CaptureError,
        capture.PermissionLikelyMissing,
        capture.WindowNotFound,
        ocr.OcrError,
    ) as exc:
        _emit({"fatal": True, "error": str(exc)})
        rc = 1
    finally:
        sys.stdout = old
        if fh is not None:
            fh.close()
            print("输出已写入 %s" % path)
    if rc:
        sys.exit(rc)


if __name__ == "__main__":
    main()
