#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断并修复「日志定时上传」失败（跨平台，Windows 为主）。

背景（2026-12-12 排查）：
    日志上传失败最常见的原因是「找不到 git」。logsync.find_git() 只认两处：
      1) 系统 PATH 里的 git；
      2) Windows 便携 MinGit：%LOCALAPPDATA%\\wxmacro-git\\bin\\git.exe。
    两台 Windows 虚拟机既没把 git 装进 PATH、也没装便携 MinGit，于是
    好运气 / 龙霸天徒弟king 一直返回「找不到 git」、日志停在 12-07 不再上传；
    Mac 主机 PATH 里有 git，所以龙霸天正常上传。

本脚本做三件事：
    1. 诊断：列出 git 候选位置、哪些存在、logsync 会选哪个，给出结论。
    2. 修复（--fix）：Windows 上若找不到 git，自动下载官方便携 MinGit 并解压到
       %LOCALAPPDATA%\\wxmacro-git\\（约 30MB，一次性）；找到系统 git 但不在
       logsync 可见位置时，复制到便携目录兜底。macOS 只提示，不自动下载。
    3. 验证（--sync）：修好后立即跑一次 logsync.sync_once，验证能否真正推送。

用法：
    python tools/fix_log_upload.py                 # 只诊断，不改任何东西
    python tools/fix_log_upload.py --fix           # 诊断 + 修复（安装缺失 git）
    python tools/fix_log_upload.py --fix --sync    # 修复后立即上传一次
    python tools/fix_log_upload.py --config config.yaml   # 指定配置（默认自动找）
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

# 让脚本能 import wxmacro（脚本在 tools/ 下，父目录即运行根目录）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

IS_WINDOWS = os.name == "nt"

# logsync 认的便携 git 位置（仅 Windows）
PORTABLE_ROOT = os.path.expandvars(r"%LOCALAPPDATA%\wxmacro-git") if IS_WINDOWS else ""
PORTABLE_GIT = os.path.join(PORTABLE_ROOT, "bin", "git.exe") if IS_WINDOWS else ""

# MinGit 官方下载兜底（GitHub API 匿名有 60 次/小时限流，失败时按序尝试）
_MINGIT_API = "https://api.github.com/repos/git-for-windows/git/releases/latest"
_MINGIT_FALLBACK = [
    "https://github.com/git-for-windows/git/releases/download/v2.47.1.windows.2/MinGit-2.47.1-64-bit.zip",
    "https://github.com/git-for-windows/git/releases/download/v2.46.0.windows.1/MinGit-2.46.0-64-bit.zip",
]


def _windows_common_git():
    """Windows 上常见的系统 git 安装路径（不在 PATH 时也能被发现）。"""
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LocalAppData", ""),
    ]
    out = []
    for root in roots:
        if not root:
            continue
        for sub in ("Git\\cmd\\git.exe", "Git\\bin\\git.exe", "Programs\\Git\\cmd\\git.exe"):
            p = os.path.join(root, sub)
            if p not in out:
                out.append(p)
    return out


def _macos_common_git():
    return ["/usr/bin/git", "/usr/local/bin/git", "/opt/homebrew/bin/git"]


def find_candidates():
    """返回 [(路径, 是否存在, 说明)]，与 logsync.find_git 的查找顺序对齐。"""
    cands = []
    via_path = shutil.which("git")
    cands.append((via_path or "", bool(via_path), "PATH 里的 git"))
    if IS_WINDOWS:
        cands.append((PORTABLE_GIT, os.path.isfile(PORTABLE_GIT), "便携 MinGit"))
        for p in _windows_common_git():
            cands.append((p, os.path.isfile(p), "系统安装路径"))
    else:
        for p in _macos_common_git():
            cands.append((p, os.path.isfile(p), "常见安装路径"))
    return cands


def _run(cmd, timeout=30):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        return -1, "", "命令不存在: %s" % cmd[0]
    except subprocess.SubprocessError as exc:
        return -1, "", str(exc)


def diagnose():
    print("== 诊断 git 可用性 ==")
    cands = find_candidates()
    found = [p for p, ok, _ in cands if ok]
    for p, ok, label in cands:
        mark = "OK " if ok else "-- "
        print("  [%s] %-14s %s" % (mark, label, p or "(未找到)"))

    if not found:
        print("\n结论：找不到任何 git，日志上传会持续失败（找不到 git）。")
        return None
    print("\n结论：能找到 git，日志上传的「找不到 git」问题已解除。")
    # 进一步看 SSH 到日志仓库是否通（认证层问题单独报）
    try:
        from wxmacro import logsync
        chosen = logsync.find_git()
    except Exception:
        chosen = found[0]
    print("  logsync.find_git() 将选用：%s" % chosen)
    return found


def _git_version(path):
    rc, out, err = _run([path, "--version"])
    if rc == 0:
        return out
    return err or "exit=%s" % rc


def _mingit_candidates():
    """返回 MinGit 下载 URL 候选：GitHub API 取 latest 优先，失败则用固定版本兜底。"""
    import json
    import urllib.request
    try:
        req = urllib.request.Request(_MINGIT_API, headers={"User-Agent": "wxmacro-fix"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            if name.startswith("MinGit-") and name.endswith("-64-bit.zip") \
                    and ".windows." not in name:
                return [asset["browser_download_url"]] + list(_MINGIT_FALLBACK)
    except Exception as exc:
        print("  GitHub API 取 MinGit 地址失败：%s" % exc)
    return list(_MINGIT_FALLBACK)


def _download_file(url, dest):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "wxmacro-fix"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)


def _install_mingit_windows():
    """下载并安装便携 MinGit 到 %LOCALAPPDATA%\\wxmacro-git。成功返回 git.exe 路径。"""
    print("== 安装便携 MinGit（一次性，约 30MB）==")
    urls = _mingit_candidates()
    if not urls:
        print("  无法确定 MinGit 下载地址，请手动下载 MinGit 并解压到：")
        print("    %s" % PORTABLE_ROOT)
        return ""
    tmp_zip = os.path.join(tempfile.gettempdir(), "wxmacro_mingit.zip")
    tmp_extract = tempfile.mkdtemp(prefix="wxmacro_mingit_")
    downloaded = False
    for url in urls:
        try:
            print("  下载：%s" % url)
            _download_file(url, tmp_zip)
            downloaded = True
            break
        except Exception as exc:
            print("  下载失败：%s" % exc)
    if not downloaded:
        print("  所有下载地址均失败。请手动下载 MinGit 并解压到 %s" % PORTABLE_ROOT)
        shutil.rmtree(tmp_extract, ignore_errors=True)
        return ""
    try:
        print("  解压：%s" % tmp_extract)
        with zipfile.ZipFile(tmp_zip) as zf:
            zf.extractall(tmp_extract)
        # MinGit zip 解压后是单个顶层目录（如 MinGit-64-bit-2.47.1）
        top = [os.path.join(tmp_extract, d) for d in os.listdir(tmp_extract)
               if os.path.isdir(os.path.join(tmp_extract, d))]
        if len(top) != 1:
            print("  解压目录结构异常，跳过。请手动安装 MinGit 到 %s" % PORTABLE_ROOT)
            return ""
        src = top[0]
        os.makedirs(PORTABLE_ROOT, exist_ok=True)
        for item in os.listdir(src):
            s = os.path.join(src, item)
            d = os.path.join(PORTABLE_ROOT, item)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            else:
                shutil.copy2(s, d)
        git_exe = os.path.join(PORTABLE_ROOT, "bin", "git.exe")
        if os.path.isfile(git_exe):
            print("  已安装：%s" % git_exe)
            return git_exe
        print("  解压完成但未找到 bin\\git.exe，请手动检查 %s" % PORTABLE_ROOT)
        return ""
    except Exception as exc:
        print("  下载/安装失败：%s" % exc)
        return ""
    finally:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        shutil.rmtree(tmp_extract, ignore_errors=True)


def fix():
    cands = find_candidates()
    found = [p for p, ok, _ in cands if ok]
    if found:
        # 已有 git，但 logsync 可能认不到（例如系统 git 不在 PATH、便携位置为空）
        try:
            from wxmacro import logsync
            chosen = logsync.find_git()
        except Exception:
            chosen = ""
        if chosen:
            print("git 已就绪，无需修复：%s（%s）" % (chosen, _git_version(chosen)))
            return chosen
        # logsync 认不到，但系统有 git：复制到便携目录让 logsync 找到
        if IS_WINDOWS and PORTABLE_GIT:
            os.makedirs(os.path.dirname(PORTABLE_GIT), exist_ok=True)
            shutil.copy2(found[0], PORTABLE_GIT)
            print("已把系统 git 复制到便携目录供 logsync 使用：%s" % PORTABLE_GIT)
            return PORTABLE_GIT
        print("找到 git 但 logsync 认不到，且非 Windows 无法兜底。请把 git 加入 PATH。")
        return ""

    print("找不到 git。")
    if IS_WINDOWS:
        return _install_mingit_windows()
    print("macOS 不自动下载。请安装 git：`xcode-select --install` 或 `brew install git`。")
    return ""


def _find_config(arg_path):
    """确定 config.yaml：显式参数 > 脚本父目录 > 父目录的 windows/ 子目录。"""
    if arg_path:
        p = os.path.abspath(arg_path)
        return p if os.path.isfile(p) else ""
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(base, "config.yaml"),
                 os.path.join(base, "windows", "config.yaml")):
        if os.path.isfile(cand):
            return cand
    return ""


def sync_now(config_path):
    """修复后立即跑一次日志上传，输出结果字典。"""
    from wxmacro import logsync
    from wxmacro.config import Config
    cfg = Config.load(config_path)
    # 微信号沿用 scheduler.counter_instance 的规则
    try:
        from wxmacro import scheduler
        instance = scheduler.counter_instance(cfg)
    except Exception:
        instance = cfg.raw.get("mission", {}).get("reply_mentions", ["unknown"])[0].lstrip("@")
    print("== 立即上传一次（微信号：%s）==" % instance)
    out = logsync.sync_once(cfg, instance)
    print("结果：%s" % out)
    return out


def main():
    ap = argparse.ArgumentParser(description="诊断并修复日志定时上传的 git 缺失问题")
    ap.add_argument("--fix", action="store_true", help="自动修复（Windows 下载安装便携 MinGit）")
    ap.add_argument("--sync", action="store_true", help="修复后立即上传一次")
    ap.add_argument("--config", default="", help="配置文件路径，默认自动查找")
    args = ap.parse_args()

    diagnose()
    if args.fix:
        print()
        chosen = fix()
        if chosen:
            print("\n修复完成，git 可用：%s" % _git_version(chosen))
        else:
            print("\n未能自动修复，请按上面的提示手动处理。")
    if args.sync:
        cfg_path = _find_config(args.config)
        if not cfg_path:
            print("\n未找到 config.yaml，跳过上传。可用 --config 指定。")
            return 1
        out = sync_now(cfg_path)
        if out.get("status") != "sent":
            print("\n上传仍未成功，失败原因：%s" % out.get("why"))
            return 1
        print("\n上传成功。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
