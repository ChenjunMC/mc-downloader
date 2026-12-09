"""原版（Vanilla）安装：版本清单 → 版本 JSON → 客户端 / 依赖库 / 资源文件。"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import time

from .net import Task
from .sources import APP_DIR

CACHE_DIR = os.path.join(APP_DIR, "cache")

def _os_name():
    if os.name == "nt":
        return "windows"
    if platform.system() == "Darwin":
        return "osx"
    return "linux"

OS_NAME = _os_name()
_MACHINE = platform.machine().lower()
if _MACHINE in ("x86_64", "amd64"):
    ARCH = "x86_64"
    ARCH_BITS = "64"
elif _MACHINE in ("aarch64", "arm64"):
    ARCH = "arm64"
    ARCH_BITS = "64"
else:
    ARCH = "x86"
    ARCH_BITS = "32"

CPU_COUNT = os.cpu_count() or 8


# --------------------------------------------------------------------------- #
#  规则 / 依赖库解析
# --------------------------------------------------------------------------- #
def rules_allow(rules, features=None):
    if not rules:
        return True
    result = False
    for rule in rules:
        action = rule.get("action", "allow")
        ok = True
        os_rule = rule.get("os") or {}
        if "name" in os_rule and os_rule["name"] != OS_NAME:
            ok = False
        if "arch" in os_rule:
            want = os_rule["arch"]
            if want == "x86" and ARCH != "x86":
                ok = False
            elif want in ("x86_64", "amd64") and ARCH not in ("x86_64",):
                ok = False
            elif want == "arm64" and ARCH != "arm64":
                ok = False
        if "version" in os_rule and ok:
            try:
                if not re.search(os_rule["version"], platform.release()):
                    ok = False
            except re.error:
                ok = True
        feats = rule.get("features") or {}
        if feats:
            for key, want in feats.items():
                if bool((features or {}).get(key, False)) != bool(want):
                    ok = False
        if ok:
            result = action == "allow"
    return result


def parse_lib_name(name):
    """group:artifact:version[:classifier][@ext]"""
    ext = "jar"
    if "@" in name:
        name, ext = name.split("@", 1)
    parts = name.split(":")
    group = parts[0]
    artifact = parts[1] if len(parts) > 1 else ""
    version = parts[2] if len(parts) > 2 else ""
    classifier = parts[3] if len(parts) > 3 else ""
    return group, artifact, version, classifier, ext


def maven_path(group, artifact, version, classifier="", ext="jar"):
    fn = f"{artifact}-{version}"
    if classifier:
        fn += f"-{classifier}"
    fn += f".{ext}"
    return "/".join([group.replace(".", "/"), artifact, version, fn])


def lib_artifact(lib):
    """返回 (maven相对路径, sha1, size, 官方URL) 或 None"""
    dl = lib.get("downloads") or {}
    art = dl.get("artifact")
    if art and art.get("path"):
        return art["path"], art.get("sha1", ""), art.get("size", 0), art.get("url", "")
    name = lib.get("name")
    if not name:
        return None
    group, artifact, version, classifier, ext = parse_lib_name(name)
    path = maven_path(group, artifact, version, classifier, ext)
    base = lib.get("url", "")
    url = base.rstrip("/") + "/" + path if base else ""
    return path, "", 0, url


def lib_native(lib):
    """老版本（含 natives 字段）的原生库，返回 (path, sha1, size, url, extract) 或 None"""
    natives = lib.get("natives") or {}
    cls = natives.get(OS_NAME)
    if not cls:
        return None
    cls = cls.replace("${arch}", ARCH_BITS)
    dl = lib.get("downloads") or {}
    art = (dl.get("classifiers") or {}).get(cls)
    if art and art.get("path"):
        return art["path"], art.get("sha1", ""), art.get("size", 0), art.get("url", ""), lib.get("extract")
    group, artifact, version, _, ext = parse_lib_name(lib.get("name", ""))
    if not artifact:
        return None
    path = maven_path(group, artifact, version, cls, ext)
    base = lib.get("url", "")
    url = base.rstrip("/") + "/" + path if base else ""
    return path, "", 0, url, lib.get("extract")


def is_modern_natives(name):
    """1.19+ 原生库是独立依赖项，需要放进 classpath。"""
    return ":natives-" in (name or "") or (name or "").endswith(":natives-macos-arm64")


# --------------------------------------------------------------------------- #
#  版本清单
# --------------------------------------------------------------------------- #
def _cache_path(name):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, name)


def manifest(mirrors, dl, force=False, ttl=1800):
    path = _cache_path("version_manifest_v2.json")
    if not force and os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        try:
            with open(path, "r", encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            pass
    try:
        data = dl.get_json(mirrors.manifest_urls(), "版本清单")
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(data, fp)
        return data
    except Exception:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fp:
                return json.load(fp)
        raise


def version_entry(mf, version_id):
    for v in mf.get("versions", []):
        if v.get("id") == version_id:
            return v
    return None


# --------------------------------------------------------------------------- #
#  任务构造
# --------------------------------------------------------------------------- #
def build_core_tasks(root, vjson, mirrors):
    """客户端 jar + 依赖库 + 资源索引 + 日志配置"""
    vid = vjson["id"]
    tasks = []

    # 客户端 jar
    client = (vjson.get("downloads") or {}).get("client") or {}
    if True:
        urls = mirrors.urls(client.get("url", ""), kind="client", id=vid)
        tasks.append(Task(
            dest=os.path.join(root, "versions", vid, f"{vid}.jar"),
            urls=urls,
            sha1=client.get("sha1", ""),
            size=client.get("size", 0),
            label=f"{vid}.jar（客户端）",
            kind="client",
        ))

    # 资源索引（下载完才能解析对象列表）
    aidx = vjson.get("assetIndex") or {}
    if aidx.get("url"):
        tasks.append(Task(
            dest=os.path.join(root, "assets", "indexes", f"{aidx['id']}.json"),
            urls=mirrors.urls(aidx["url"], kind="asset_index", id=aidx["id"]),
            sha1=aidx.get("sha1", ""),
            size=aidx.get("size", 0),
            label=f"{aidx['id']}.json（资源索引）",
            kind="asset_index",
        ))

    # 日志配置
    log_cfg = ((vjson.get("logging") or {}).get("client") or {}).get("file") or {}
    if log_cfg.get("url"):
        tasks.append(Task(
            dest=os.path.join(root, "assets", "log_configs", log_cfg.get("id", "client.xml")),
            urls=mirrors.urls(log_cfg["url"], kind="log_config"),
            sha1=log_cfg.get("sha1", ""),
            size=log_cfg.get("size", 0),
            label=f"{log_cfg.get('id', 'client.xml')}（日志配置）",
            kind="log_config",
        ))

    # 依赖库
    seen = set()
    for lib in vjson.get("libraries", []):
        if not rules_allow(lib.get("rules")):
            continue
        art = lib_artifact(lib)
        if art:
            path, sha1, size, url = art
            if path not in seen:
                seen.add(path)
                tasks.append(Task(
                    dest=os.path.join(root, "libraries", *path.split("/")),
                    urls=mirrors.urls(url, kind="library") if url else [],
                    sha1=sha1, size=size,
                    label=os.path.basename(path), kind="library",
                ))
        nat = lib_native(lib)
        if nat:
            path, sha1, size, url, _extract = nat
            if path not in seen:
                seen.add(path)
                tasks.append(Task(
                    dest=os.path.join(root, "libraries", *path.split("/")),
                    urls=mirrors.urls(url, kind="library") if url else [],
                    sha1=sha1, size=size,
                    label=os.path.basename(path), kind="native",
                ))
    return tasks


def build_asset_tasks(root, root_dir, index, mirrors, limit=None):
    tasks = []
    objects = index.get("objects") or {}
    base = os.path.join(root, "assets", "objects")
    for name, obj in objects.items():
        h = obj.get("hash")
        if not h:
            continue
        task = Task(
            dest=os.path.join(base, h[:2], h),
            urls=mirrors.urls(f"https://resources.download.minecraft.net/{h[:2]}/{h}", kind="asset", hash=h),
            sha1=h, size=obj.get("size", 0),
            label=os.path.basename(name), kind="asset",
        )
        tasks.append(task)
        if limit and len(tasks) >= limit:
            break
    return tasks


def copy_virtual(root, vjson, index, log):
    """老版本（1.7 以前）需要把资源复制成目录结构。"""
    aid = (vjson.get("assetIndex") or {}).get("id")
    if not aid:
        return
    virtual = bool(index.get("virtual"))
    map_to_resources = bool(index.get("map_to_resources"))
    if not (virtual or map_to_resources):
        return
    targets = []
    if virtual:
        targets.append(os.path.join(root, "assets", "virtual", aid))
    if map_to_resources:
        targets.append(os.path.join(root, "resources"))
    obj_root = os.path.join(root, "assets", "objects")
    count = 0
    for name, obj in (index.get("objects") or {}).items():
        h = obj.get("hash")
        if not h:
            continue
        src = os.path.join(obj_root, h[:2], h)
        if not os.path.exists(src):
            continue
        for tdir in targets:
            dst = os.path.join(tdir, *name.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(dst):
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copyfile(src, dst)
        count += 1
    if count:
        log(f"已为老版本整理 {count} 个资源文件")


# --------------------------------------------------------------------------- #
#  安装
# --------------------------------------------------------------------------- #
def install_vanilla(root, version_id, mirrors, dl, progress, log,
                    core_window=(0.0, 0.3), assets_window=(0.3, 0.85), skip_assets=False):
    mf = manifest(mirrors, dl)
    entry = version_entry(mf, version_id)
    if not entry:
        raise RuntimeError(f"版本清单里没有 {version_id}")

    progress.set_phase(f"获取 {version_id} 版本信息", core_window)
    raw = dl.get_bytes(mirrors.urls(entry["url"], kind="version_json", id=version_id),
                       timeout_note=f"{version_id}.json")
    vjson = json.loads(raw.decode("utf-8"))
    vjson.setdefault("id", version_id)

    vdir = os.path.join(root, "versions", vjson["id"])
    os.makedirs(vdir, exist_ok=True)
    ensure_launcher_profile(root)
    with open(os.path.join(vdir, f"{vjson['id']}.json"), "w", encoding="utf-8") as fp:
        json.dump(vjson, fp, ensure_ascii=False, indent=2)

    log(f"版本 {vjson['id']}（{vjson.get('type', '?')}）需要 Java {vjson.get('javaVersion', {}).get('majorVersion', '?')}")

    tasks = build_core_tasks(root, vjson, mirrors)
    progress.set_phase(f"下载 {vjson['id']} 核心文件（客户端 + 依赖库）", core_window)
    errors = dl.run(tasks, f"{vjson['id']} 核心文件")
    if errors:
        raise RuntimeError(f"{len(errors)} 个核心文件下载失败，请更换下载源后重试")

    if skip_assets:
        log("已跳过资源文件（--skip-assets）")
        return {"version": vjson, "dir": vdir, "assets_skipped": True}

    aidx = vjson.get("assetIndex") or {}
    index_path = os.path.join(root, "assets", "indexes", f"{aidx.get('id')}.json")
    if not os.path.exists(index_path):
        log("未取到资源索引，跳过资源下载", "warn")
        return {"version": vjson, "dir": vdir}

    with open(index_path, "r", encoding="utf-8") as fp:
        index = json.load(fp)
    objects = index.get("objects") or {}
    total_mb = sum(o.get("size", 0) for o in objects.values()) / 1048576
    log(f"资源索引 {aidx.get('id')}：{len(objects)} 个文件，约 {total_mb:.0f} MB")

    progress.set_phase(f"下载资源文件（{len(objects)} 个）", assets_window)
    tasks = build_asset_tasks(root, vdir, index, mirrors)
    errors = dl.run(tasks, "资源文件")
    if errors:
        log(f"{len(errors)} 个资源文件失败（游戏仍可启动，纹理可能缺失）", "warn")

    copy_virtual(root, vjson, index, log)
    return {"version": vjson, "dir": vdir, "index": index}


def ensure_launcher_profile(root):
    """部分安装器（NeoForge / Forge）要求目录里有 launcher_profiles.json。"""
    path = os.path.join(root, "launcher_profiles.json")
    if os.path.exists(path):
        return
    data = {
        "profiles": {},
        "settings": {"language": "zh_CN", "showMenu": True},
        "version": 3,
        "launcherVersion": {"name": "2.1.1", "format": 21},
    }
    try:
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
    except OSError:
        pass


def version_jar(root, version_id):
    return os.path.join(root, "versions", version_id, f"{version_id}.jar")


def read_version_json(root, version_id):
    path = os.path.join(root, "versions", version_id, f"{version_id}.json")
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


def resolve_inherits(root, vjson, _depth=0):
    """沿 inheritsFrom 链合并出一个完整版本（launch 用）。"""
    if _depth > 5:
        return vjson
    parent_id = vjson.get("inheritsFrom")
    if not parent_id:
        return vjson
    try:
        parent = read_version_json(root, parent_id)
    except Exception:
        return vjson
    parent = resolve_inherits(root, parent, _depth + 1)
    return merge_version(parent, vjson)


def _lib_key(lib):
    group, artifact, _v, classifier, _ext = parse_lib_name(lib.get("name", ""))
    return (group, artifact, classifier)


def merge_version(parent, child):
    out = json.loads(json.dumps(parent))
    out["id"] = child.get("id", parent.get("id"))
    if child.get("mainClass"):
        out["mainClass"] = child["mainClass"]
    libs = []
    index = {}
    for lib in list(parent.get("libraries") or []) + list(child.get("libraries") or []):
        key = _lib_key(lib)
        if key in index:
            libs[index[key]] = lib
        else:
            index[key] = len(libs)
            libs.append(lib)
    out["libraries"] = libs

    pa = parent.get("arguments") or {}
    ca = child.get("arguments") or {}
    if pa or ca:
        out["arguments"] = {
            "game": list(pa.get("game") or []) + list(ca.get("game") or []),
            "jvm": list(pa.get("jvm") or []) + list(ca.get("jvm") or []),
        }
    if parent.get("minecraftArguments") or child.get("minecraftArguments"):
        out["minecraftArguments"] = " ".join(
            x for x in [parent.get("minecraftArguments", ""), child.get("minecraftArguments", "")] if x
        ).strip()
    if child.get("javaVersion"):
        out["javaVersion"] = child["javaVersion"]
    out.pop("inheritsFrom", None)
    return out
