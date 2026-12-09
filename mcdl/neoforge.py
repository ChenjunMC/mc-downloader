"""NeoForge 安装。

思路（也是"不卡 95%"的关键）：
  官方安装器会自己按顺序、单线程地从 maven.neoforged.net 拉几十个 jar，
  国内网络下经常卡在最后一两个大文件上（典型就是 95%）。
  这里改成：
      1) 从镜像把 installer.jar 拿下来；
      2) 解析它内部的 install_profile.json / version.json，得到**完整**依赖清单；
      3) 用 16 线程从镜像把这些 jar 全部提前下好、按 SHA-1 校验落位；
      4) 最后让官方安装器以 --offline 在本地跑（只做解包和打补丁，不联网）。
  install_profile.json 里声明的 "mirrorList" 也印证了安装器本身是支持镜像的。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import zipfile

from .game import lib_artifact, lib_native, resolve_inherits, rules_allow
from .java import pick as pick_java
from .net import Task

MAVEN = "https://maven.neoforged.net/releases/"
METADATA_TTL = 1800
_mem_cache = {}


def loader_artifact(mc_version: str):
    """返回 (maven artifactId, 版本前缀)。"""
    if mc_version == "1.20.1":
        return "forge", "1.20.1-"
    if mc_version.startswith("1."):
        return "neoforge", mc_version[2:] + "."
    return "neoforge", mc_version + "."


def _num_key(text):
    parts = re.findall(r"\d+", text)
    return tuple(int(x) for x in parts[:4])


def installer_path(artifact, version):
    return f"net/neoforged/{artifact}/{version}/{artifact}-{version}-installer.jar"


def list_versions(mc_version, mirrors, dl, include_beta=False, force=False):
    artifact, prefix = loader_artifact(mc_version)
    key = (artifact, prefix, include_beta)
    hit = _mem_cache.get(key)
    if hit and not force and time.time() - hit[0] < METADATA_TTL:
        return hit[1]

    meta_url = f"{MAVEN}net/neoforged/{artifact}/maven-metadata.xml"
    xml = dl.get_text(mirrors.urls(meta_url), note=f"{artifact} 版本列表")
    allv = re.findall(r"<version>(.*?)</version>", xml)
    picked = []
    for v in allv:
        if not v.startswith(prefix):
            continue
        tail = v[len(prefix):]
        if not tail or not tail[0].isdigit():
            continue
        stable = not re.search(r"alpha|beta|pre|rc|snapshot", v, re.I)
        if not stable and not include_beta:
            continue
        picked.append({"version": v, "stable": stable})
    picked.sort(key=lambda x: _num_key(x["version"]), reverse=True)
    _mem_cache[key] = (time.time(), picked)
    return picked


# --------------------------------------------------------------------------- #
#  安装
# --------------------------------------------------------------------------- #
def _read_zip_json(zf, name):
    try:
        with zf.open(name) as fp:
            return json.loads(fp.read().decode("utf-8", "replace"))
    except KeyError:
        return None


def _installer_libs(profile, vjson):
    """install_profile + version.json 里所有需要的 maven 依赖，去重。"""
    tasks = []
    seen = set()
    for source in (profile.get("libraries") or [], vjson.get("libraries") or []):
        for lib in source:
            if lib.get("rules") and not rules_allow(lib.get("rules")):
                continue
            art = lib_artifact(lib)
            if not art:
                continue
            path, sha1, size, url = art
            if path in seen:
                continue
            seen.add(path)
            tasks.append((path, sha1, size, url))
            nat = lib_native(lib)
            if nat:
                npath, nsha, nsize, nurl, _ = nat
                if npath not in seen:
                    seen.add(npath)
                    tasks.append((npath, nsha, nsize, nurl))
    return tasks


def _run_installer(java_path, jar, root, offline, log, timeout=1200):
    cmd = [java_path, "-jar", jar, "--install-client", root]
    if offline:
        cmd.append("--offline")
    log("执行：" + " ".join(cmd))
    flags = 0
    if os.name == "nt":
        flags = 0x08000000
    try:
        # 在安装包所在目录执行，安装器自己的 .log 就不会丢到工具目录里
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, creationflags=flags,
                              cwd=os.path.dirname(os.path.abspath(jar)))
    except subprocess.TimeoutExpired:
        return False, "安装器超时（20 分钟）"
    text = proc.stdout.decode("utf-8", "replace")
    tail = "\n".join(text.strip().splitlines()[-25:])
    log(tail)
    return proc.returncode == 0, tail


def install(root, mc_version, loader_version, name, mirrors, dl, progress, log,
            window=(0.6, 1.0), java_path=None):
    artifact, _prefix = loader_artifact(mc_version)
    rel = installer_path(artifact, loader_version)
    url = MAVEN + rel
    fname = os.path.basename(rel)
    cache_dir = os.path.join(root, "cache", "installers")
    os.makedirs(cache_dir, exist_ok=True)
    jar = os.path.join(cache_dir, fname)

    progress.set_phase(f"下载 NeoForge {loader_version} 安装包", window)
    task = Task(dest=jar, urls=mirrors.urls(url), size=0,
                label=f"{fname}", kind="installer")
    errs = dl.run([task], "NeoForge 安装包")
    if errs or not os.path.exists(jar):
        raise RuntimeError("NeoForge 安装包下载失败，请换源重试")

    log(f"解析 {fname}（{os.path.getsize(jar) / 1048576:.1f} MB）")
    with zipfile.ZipFile(jar) as zf:
        vjson = _read_zip_json(zf, "version.json")
        profile = _read_zip_json(zf, "install_profile.json") or {}
    if not vjson:
        raise RuntimeError("安装包里没有 version.json，文件可能损坏")

    profile_version = (profile.get("version") or vjson.get("id") or "").strip()
    if not profile_version:
        raise RuntimeError("无法确定 NeoForge 版本 id")

    # 2) 预下载全部依赖
    libs = _installer_libs(profile, vjson)
    progress.set_phase(f"预下载 NeoForge 依赖（{len(libs)} 个）", window)
    tasks = []
    for path, sha1, size, lib_url in libs:
        if not lib_url:
            continue
        tasks.append(Task(
            dest=os.path.join(root, "libraries", *path.split("/")),
            urls=mirrors.urls(lib_url),
            sha1=sha1, size=size,
            label=os.path.basename(path), kind="neoforge-lib",
        ))
    errs = dl.run(tasks, "NeoForge 依赖库")
    if errs:
        log(f"有 {len(errs)} 个依赖没下下来，安装器会尝试自己补（可能变慢）", "warn")

    # 3) 本地跑官方安装器
    progress.set_phase("本地组装 NeoForge（不联网）", window, keep=True)
    merged = resolve_inherits(root, {**vjson, "id": name})
    need_java = int((merged.get("javaVersion") or {}).get("majorVersion")
                    or (vjson.get("javaVersion") or {}).get("majorVersion") or 17)
    java = pick_java(min_major=need_java, preferred=java_path)
    if not java:
        raise RuntimeError(f"没有找到可用的 Java（这个版本需要 Java {need_java}+）。"
                           "请安装对应 Java，或在设置里指定 java 路径。")
    log(f"使用 Java：{java['path']}（{java['major']}）")

    ok, tail = _run_installer(java["path"], jar, root, True, log)
    if not ok:
        log("离线安装失败，改为允许安装器联网重试一次…", "warn")
        ok, tail = _run_installer(java["path"], jar, root, False, log)
    if not ok:
        raise RuntimeError("NeoForge 安装器执行失败：\n" + tail)

    src_dir = os.path.join(root, "versions", profile_version)
    src_json = os.path.join(src_dir, f"{profile_version}.json")
    if not os.path.exists(src_json):
        raise RuntimeError(f"安装器没有生成 {profile_version}.json，请检查上面的日志")

    # 4) 改成用户要的版本名
    final_dir = _retarget(root, profile_version, name, mc_version)
    log(f"已安装到 {final_dir}", "ok")
    return {
        "version": name,
        "loader": loader_version,
        "dir": final_dir,
        "jar": os.path.join(final_dir, f"{name}.jar"),
    }


def _copy_or_link(src, dst):
    if os.path.exists(dst):
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def _retarget(root, profile_version, name, mc_version):
    src_dir = os.path.join(root, "versions", profile_version)
    if name == profile_version:
        return src_dir
    dst_dir = os.path.join(root, "versions", name)
    os.makedirs(dst_dir, exist_ok=True)

    src_json = os.path.join(src_dir, f"{profile_version}.json")
    with open(src_json, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    data["id"] = name
    with open(os.path.join(dst_dir, f"{name}.json"), "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)

    # 版本 jar：老版本（1.20.1）安装器会生成打过补丁的 jar，优先用它
    src_jar = os.path.join(src_dir, f"{profile_version}.jar")
    dst_jar = os.path.join(dst_dir, f"{name}.jar")
    if os.path.exists(src_jar):
        _copy_or_link(src_jar, dst_jar)
    else:
        origin = os.path.join(root, "versions", mc_version, f"{mc_version}.jar")
        if os.path.exists(origin):
            _copy_or_link(origin, dst_jar)
    return dst_dir
