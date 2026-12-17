"""定时把运行日志同步到独立私有 Git 仓库，不影响微信任务。"""
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime

DEFAULT_INTERVAL_SEC = 1800
CLONE_DIR = "log-upload"


def _settings(cfg):
    raw = cfg.raw.get("log_upload") or {}
    if raw.get("enabled") is not True or not str(raw.get("repo") or "").strip():
        return None
    try:
        interval = max(60, int(raw.get("interval_sec", DEFAULT_INTERVAL_SEC)))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_SEC
    return {"repo": str(raw["repo"]).strip(), "interval": interval}


def safe_instance(value):
    """微信号作为一级目录；过滤路径分隔符和 Windows 非法文件名字符。"""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "").strip())
    name = name.strip(" .")[:64]
    return name or "unknown"


def source_files(cfg):
    """只返回每日 JSONL 与 mission.log，其他状态、截图和配置一律不带入。

    每日 JSONL 进同名日期文件夹（20261216/20261216.jsonl），即「当天日志一个文件夹」；
    mission.log 是累计追加的大文件，只在实例根目录保留最新一份（靠 git diff 增量），
    不每天整份复制，避免仓库膨胀。
    """
    out = []
    log_dir = os.path.join(cfg.state_dir, "logs")
    try:
        names = os.listdir(log_dir)
    except OSError:
        names = []
    for name in sorted(names):
        if re.fullmatch(r"\d{8}\.jsonl", name):
            src = os.path.join(log_dir, name)
            if os.path.isfile(src):
                day = name[:8]  # YYYYmmdd，当天日志进同名日期文件夹
                out.append((src, day + "/" + name))
    mission = os.path.join(cfg.state_dir, "mission.log")
    if os.path.isfile(mission):
        out.append((mission, "mission.log"))
    return out


class LogSyncError(Exception):
    pass


def find_git():
    exe = shutil.which("git")
    if exe:
        return exe
    portable = os.path.expandvars(r"%LOCALAPPDATA%\wxmacro-git\bin\git.exe")
    if os.path.isfile(portable):
        return portable
    return ""


def _clean_error(text):
    text = str(text or "")
    text = re.sub(r"https?://[^\s/]+:[^\s@]+@", "https://***:***@", text)
    return text.strip()[-1200:]


def _run(cmd, cwd, env, check=True):
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True,
                              text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LogSyncError(str(exc))
    if check and proc.returncode != 0:
        raise LogSyncError(_clean_error(proc.stderr or proc.stdout) or
                           "命令退出码 %s" % proc.returncode)
    return proc


def _git_env():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
    return env


def _self_heal(root, git, env):
    """修复常见卡死：半途 rebase/merge、陈旧 index.lock。任何失败都忽略，交给后续步骤判定。"""
    git_dir = os.path.join(root, ".git")
    if any(os.path.isdir(os.path.join(git_dir, d)) for d in ("rebase-merge", "rebase-apply")):
        _run([git, "rebase", "--abort"], root, env, check=False)
    if os.path.isfile(os.path.join(git_dir, "MERGE_HEAD")):
        _run([git, "merge", "--abort"], root, env, check=False)
    lock = os.path.join(git_dir, "index.lock")
    if os.path.isfile(lock):
        try:
            if time.time() - os.path.getmtime(lock) > 60:  # 只清 60 秒以上的陈旧锁
                os.remove(lock)
        except OSError:
            pass


def _integrate_remote(root, git, env):
    """把 origin/main 并进本地，冲突一律以本机为准。

    本机 state_dir 里的日志是整份快照（每天一个 jsonl + 累计 mission.log），
    进这里之前刚拷过，冲突时本机内容不会比远端旧；别的微信号目录不会冲突，
    照常并进来。2026-12-17 实测：远端有一次把当天日志截成 2 行，之后每轮
    pull --rebase 都撞同一个冲突，自愈只中止不解决，上传整整卡死一上午。
    """
    _run([git, "fetch", "origin", "main"], root, env)
    merged = _run([git, "-c", "user.name=wxmacro-log-uploader",
                   "-c", "user.email=wxmacro-log-uploader@localhost",
                   "merge", "-X", "ours", "--no-edit", "origin/main"], root, env, check=False)
    if merged.returncode != 0:
        _run([git, "merge", "--abort"], root, env, check=False)
        raise LogSyncError(_clean_error(merged.stderr or merged.stdout))


def sync_once(cfg, instance):
    """同步执行一次；所有失败都变成结果字典，绝不抛进调度器。"""
    sec = _settings(cfg)
    if sec is None:
        return {"status": "skipped", "why": "未启用日志上传", "instance": instance,
                "files": 0, "committed": False}
    files = source_files(cfg)
    if not files:
        return {"status": "skipped", "why": "没有可上传日志", "instance": instance,
                "files": 0, "committed": False}
    git = find_git()
    if not git:
        return {"status": "failed", "why": "找不到 git", "instance": instance,
                "files": len(files), "committed": False}
    folder = safe_instance(instance)
    root = os.path.join(cfg.state_dir, CLONE_DIR)
    env = _git_env()
    committed = False
    try:
        os.makedirs(cfg.state_dir, exist_ok=True)
        if not os.path.isdir(os.path.join(root, ".git")):
            if os.path.exists(root):
                # 坏掉的克隆（存在但不是仓库）直接重建；源日志在 state_dir，重建无损失
                shutil.rmtree(root, ignore_errors=True)
            _run([git, "clone", sec["repo"], root], None, env)
        _self_heal(root, git, env)
        for src, rel in files:
            dst = os.path.join(root, folder, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
        _run([git, "add", "--", folder], root, env)
        diff = _run([git, "diff", "--cached", "--quiet", "--", folder],
                    root, env, check=False)
        if diff.returncode not in (0, 1):
            raise LogSyncError(_clean_error(diff.stderr or diff.stdout))
        if diff.returncode == 1:
            msg = "logs: %s %s" % (folder, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            _run([git, "-c", "user.name=wxmacro-log-uploader",
                  "-c", "user.email=wxmacro-log-uploader@localhost",
                  "commit", "-m", msg, "--", folder], root, env)
            committed = True
        remote = _run([git, "ls-remote", "--heads", "origin", "main"], root, env)
        if remote.stdout.strip():
            _integrate_remote(root, git, env)
        pushed = _run([git, "push", "origin", "HEAD:main"], root, env, check=False)
        if pushed.returncode != 0:
            _integrate_remote(root, git, env)
            pushed = _run([git, "push", "origin", "HEAD:main"], root, env, check=False)
        if pushed.returncode != 0:
            raise LogSyncError(_clean_error(pushed.stderr or pushed.stdout))
        return {"status": "sent", "why": "", "instance": folder,
                "files": len(files), "committed": committed}
    except Exception as exc:
        return {"status": "failed", "why": _clean_error(exc), "instance": folder,
                "files": len(files), "committed": committed}


_WORKERS_LOCK = threading.Lock()
_WORKERS = {}


def maybe_upload(cfg, instance, on_result=None):
    """首轮立即执行；之后按 interval 节流，同一实例不并发。"""
    sec = _settings(cfg)
    if sec is None:
        return False
    key = os.path.abspath(cfg.state_dir)
    now = time.time()
    with _WORKERS_LOCK:
        rec = _WORKERS.setdefault(key, {"last_attempt": 0.0, "thread": None})
        thread = rec.get("thread")
        if thread is not None and thread.is_alive():
            return False
        if now - rec["last_attempt"] < sec["interval"]:
            return False
        rec["last_attempt"] = now

        def worker():
            try:
                out = sync_once(cfg, instance)
            except Exception as exc:
                out = {"status": "failed", "why": _clean_error(exc),
                       "instance": instance, "files": 0, "committed": False}
            if on_result is not None:
                try:
                    on_result(out)
                except Exception:
                    pass

        thread = threading.Thread(target=worker, name="log-upload", daemon=True)
        rec["thread"] = thread
        thread.start()
        return True
