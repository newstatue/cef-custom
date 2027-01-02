#!/usr/bin/env python3
"""打补丁并构建 CEF 156.0.30"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CEF = ROOT / "cef"
BUILD = ROOT / "build" / "chromium" / "src"
DEPOT_TOOLS = ROOT / "build" / "depot_tools"

CEF_VERSION = "156.0.30"
RELEASE_TAG = f"cef-{CEF_VERSION}"
OFFICIAL_URL = "https://cef-builds.spotifycdn.com"
# 各平台来源："custom" 本机编译的包，"official" 官方包；没列出的平台不提供
PLATFORM_SOURCES = {
    "macosarm64": "custom",
    "macosx64": "official",
    "windows64": "official",
    "windowsarm64": "official",
}
ALL_PLATFORMS = ["macosarm64", "macosx64", "windows64", "windowsarm64",
                 "windows32", "linux64", "linuxarm64", "linuxarm"]
LOCAL_PLATFORM = {"darwin": "macosarm64", "win32": "windows64"}.get(sys.platform)
STAGE = ROOT / "release"


def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def git(*args):
    out = subprocess.run(["git", "-C", str(CEF), *args], check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_json(url):
    with urllib.request.urlopen(url) as r:
        return json.load(r)


def download_file(url, dest, sha1):
    if dest.is_file() and sha1_of(dest) == sha1:
        print(f"已存在且校验通过: {dest.name}")
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as out:
        shutil.copyfileobj(r, out, length=1024 * 1024)
    if sha1_of(tmp) != sha1:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"SHA1 校验失败: {dest.name}")
    tmp.replace(dest)


def patch():
    base = subprocess.run(["git", "-C", str(ROOT), "rev-parse", ":cef"],
                          check=True, capture_output=True, text=True).stdout.strip()
    run(["git", "-C", str(CEF), "config", "core.autocrlf", "false"])
    run(["git", "-C", str(CEF), "checkout", "-f", "-B", "8078", base])
    patches = sorted(str(p) for p in (ROOT / "patches").glob("*.patch"))
    run(["git", "-C", str(CEF), "apply", "--index", *patches])
    run(["git", "-C", str(CEF), "commit", "-q", "-m", "应用 patches 补丁"])
    return git("rev-parse", "refs/heads/8078")


def build():
    checkout = patch()
    cmd = [sys.executable, str(CEF / "tools/automate/automate-git.py"),
           f"--download-dir={ROOT / 'build'}",
           "--branch=8078",
           f"--url={CEF.as_uri()}",
           f"--checkout={checkout}",
           "--no-distrib", "--build-target=libcef",
           "--no-debug-build", "--no-chromium-history",
           "--with-pgo-profiles"]
    if sys.platform == "darwin":
        cmd.append("--arm64-build")
    elif sys.platform == "win32":
        cmd.append("--x64-build")
    # 官方优化 + PGO 画像优化（画像由 --with-pgo-profiles 自动下载）
    env = os.environ.copy()
    env["GN_DEFINES"] = 'is_official_build=true chrome_pgo_phase=2 symbol_level=0 cc_wrapper="sccache"'
    if sys.platform == "darwin":
        env["GN_DEFINES"] += " enable_dsyms=false save_unstripped_output=false"
    run(cmd, env=env)


def incremental():
    """增量编译：只跑 autoninja，复用现有 out"""
    if not BUILD.is_dir():
        sys.exit("还没构建过，先执行构建")
    if sys.platform == "win32":
        cmd = ["cmd", "/c", str(DEPOT_TOOLS / "autoninja.bat"),
               "-C", r"out\Release_GN_x64", "libcef", "bootstrap", "bootstrapc"]
    else:
        cmd = [str(DEPOT_TOOLS / "autoninja"),
               "-C", "out/Release_GN_arm64", "libcef"]
    run(cmd, cwd=BUILD)


def package():
    """按 PLATFORM_SOURCES 打包本机 custom 包、拉官方包并生成 index.json"""
    for plat, src in PLATFORM_SOURCES.items():
        if plat not in ALL_PLATFORMS or src not in ("custom", "official"):
            sys.exit(f"PLATFORM_SOURCES 配置错误: {plat}={src}")
    customs = [p for p, s in PLATFORM_SOURCES.items() if s == "custom"]
    if customs and (len(customs) > 1 or customs[0] != LOCAL_PLATFORM):
        sys.exit(f"custom 只能填本机平台 {LOCAL_PLATFORM}")

    STAGE.mkdir(parents=True, exist_ok=True)
    index = {p: {"versions": []} for p in ALL_PLATFORMS}

    if customs:
        work = STAGE / "_build"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        # make_distrib 默认产 zip，Tauri 只认 tar.bz2，必须显式指定
        env = os.environ.copy()
        env["CEF_ARCHIVE_FORMAT"] = "tar.bz2"
        # 补丁提交会让 CEF patch 版本号 +1（156.0.31），而 Tauri 的 download-cef
        # 要求 tar 文件名、顶层目录名都以 cef_binary_{CEF_VERSION}+ 开头且
        # 版本 <= CEF_VERSION，因此用 --distrib-subdir 强制正确命名
        cef_hash = subprocess.run(
            ["git", "-C", str(BUILD / "cef"), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True).stdout.strip()[:7]
        compat = (BUILD / "cef" / "CHROMIUM_BUILD_COMPATIBILITY.txt").read_text()
        chromium_ver = re.search(r"refs/tags/(\d+\.\d+\.\d+\.\d+)", compat).group(1)
        plat_tag = {"darwin": "macosarm64", "win32": "windows64"}[sys.platform]
        subdir = f"cef_binary_{CEF_VERSION}+g{cef_hash}+chromium-{chromium_ver}_{plat_tag}"
        cmd = [sys.executable, str(BUILD / "cef/tools/make_distrib.py"),
               f"--output-dir={work}", "--minimal", "--allow-partial",
               "--ninja-build", "--no-format", "--no-symbols",  # --no-symbols 临时，之后可删
               f"--distrib-subdir={subdir}",
               "--arm64-build" if sys.platform == "darwin" else "--x64-build"]
        run(cmd, env=env)
        tars = list(work.glob("cef_binary_*_minimal.tar.bz2"))
        if len(tars) != 1:
            sys.exit(f"没找到 minimal tar.bz2 产物: {tars}")
        custom_tar = STAGE / tars[0].name
        shutil.move(str(tars[0]), custom_tar)
        lic = work / custom_tar.name[:-len(".tar.bz2")] / "LICENSE.txt"
        if lic.is_file():
            shutil.copy2(lic, STAGE / "LICENSE-CEF.txt")
        shutil.rmtree(work)

        custom_ver = custom_tar.name.removeprefix("cef_binary_").split("_")[0]
        if not custom_ver.startswith(CEF_VERSION + "+"):
            sys.exit(f"自定义包版本号不符合预期: {custom_tar.name}")
        index[customs[0]]["versions"].append({
            "channel": "stable",
            "cef_version": custom_ver,
            "files": [{"type": "minimal", "name": custom_tar.name, "sha1": sha1_of(custom_tar)}],
        })

    official = fetch_json(f"{OFFICIAL_URL}/index.json")
    for plat, src in PLATFORM_SOURCES.items():
        if src != "official":
            continue
        candidates = [v for v in official[plat]["versions"]
                      if v["cef_version"].startswith(CEF_VERSION + "+")]
        v = candidates[0] if candidates else None
        f = next((f for f in v["files"] if f["type"] == "minimal"), None) if v else None
        if not f:
            sys.exit(f"官方没有 {plat} 的 {CEF_VERSION} minimal 包")
        dest = STAGE / f["name"]
        download_file(f"{OFFICIAL_URL}/{urllib.parse.quote(f['name'])}", dest, f["sha1"])
        index[plat]["versions"].append({
            "channel": v["channel"],
            "cef_version": v["cef_version"],
            "files": [{"type": "minimal", "name": f["name"], "sha1": f["sha1"]}],
        })

    (STAGE / "index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")
    print(f"\n打包完成: {PLATFORM_SOURCES}，产物在 {STAGE}。下一步运行: python3 scripts/cef.py publish")


def publish():
    index_file = STAGE / "index.json"
    if not index_file.is_file():
        sys.exit("还没生成 index.json，先运行 package")
    index = json.loads(index_file.read_text(encoding="utf-8"))

    files = [index_file]
    for plat in ALL_PLATFORMS:
        for v in index[plat]["versions"]:
            for f in v["files"]:
                p = STAGE / f["name"]
                if not p.is_file():
                    sys.exit(f"缺少待上传文件: {p}")
                files.append(p)
    lic = STAGE / "LICENSE-CEF.txt"
    if lic.is_file():
        files.append(lic)

    probe = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--json", "url,assets"],
                           capture_output=True, text=True)
    if probe.returncode == 0:
        view = json.loads(probe.stdout)
        remote = {a["name"]: a["size"] for a in view["assets"]}
    else:
        run(["gh", "release", "create", RELEASE_TAG,
             "--title", RELEASE_TAG, "--notes", f"CEF {CEF_VERSION}（含自定义构建平台）"])
        remote = {}
    # 逐文件上传：已传过且大小一致的跳过，中断重跑只补缺的
    for p in files:
        if remote.get(p.name) == p.stat().st_size:
            print(f"已上传，跳过: {p.name}")
            continue
        run(["gh", "release", "upload", RELEASE_TAG, str(p), "--clobber"])
    run(["gh", "release", "edit", RELEASE_TAG, "--draft=false"])

    view = json.loads(subprocess.run(
        ["gh", "release", "view", RELEASE_TAG, "--json", "url,assets"],
        check=True, capture_output=True, text=True).stdout)
    remote_names = {a["name"] for a in view["assets"]}
    missing = {p.name for p in files} - remote_names
    if missing:
        sys.exit(f"远端缺少或改名了这些文件: {sorted(missing)}")

    base_url = view["url"].replace("/releases/tag/", "/releases/download/")
    print(f"\n发布成功！在 Tauri 项目里设置环境变量：\nCEF_DOWNLOAD_URL={base_url}")


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "patch":
        print(patch())
    elif action == "build":
        build()
    elif action == "compile":
        incremental()
    elif action == "package":
        package()
    elif action == "publish":
        publish()
    else:
        sys.exit("命令不正确")
