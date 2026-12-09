"""生成启动脚本（可选功能：不用别的启动器也能直接开游戏）。

生成物：
    <游戏目录>/启动游戏.bat / .sh
    <游戏目录>/versions/<版本名>/launch.py     真正的启动参数都在这里
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import zipfile

from .game import lib_artifact, lib_native, resolve_inherits, rules_allow


def _sub(text, variables):
    if not isinstance(text, str):
        return text
    for key, value in variables.items():
        text = text.replace("${" + key + "}", str(value))
    return text


def _flatten(items, variables, features=None):
    out = []
    for item in items or []:
        if isinstance(item, str):
            out.append(_sub(item, variables))
            continue
        if not isinstance(item, dict):
            continue
        if not rules_allow(item.get("rules"), features=features):
            continue
        value = item.get("value")
        if isinstance(value, str):
            out.append(_sub(value, variables))
        elif isinstance(value, list):
            out.extend(_sub(v, variables) for v in value)
    return out


def classpath_entries(root, vjson):
    lib_dir = os.path.join(root, "libraries")
    entries = []
    for lib in vjson.get("libraries") or []:
        if not rules_allow(lib.get("rules")):
            continue
        art = lib_artifact(lib)
        if not art:
            continue
        path = art[0]
        full = os.path.join(lib_dir, *path.split("/"))
        if os.path.exists(full) and full not in entries:
            entries.append(full)
    return entries


def extract_natives(root, vjson, name, log=print):
    """老版本的原生库需要解压到 natives 目录。"""
    out_dir = os.path.join(root, "versions", name, "natives")
    os.makedirs(out_dir, exist_ok=True)
    lib_dir = os.path.join(root, "libraries")
    count = 0
    for lib in vjson.get("libraries") or []:
        if not rules_allow(lib.get("rules")):
            continue
        nat = lib_native(lib)
        if not nat:
            continue
        path, _sha, _size, _url, extract = nat
        jar = os.path.join(lib_dir, *path.split("/"))
        if not os.path.exists(jar):
            continue
        exclude = list(((extract or {}).get("exclude") or [])) + ["META-INF/"]
        try:
            with zipfile.ZipFile(jar) as zf:
                for info in zf.infolist():
                    fn = info.filename
                    if info.is_dir() or any(fn.startswith(e) for e in exclude):
                        continue
                    target = os.path.join(out_dir, *fn.split("/"))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    count += 1
        except Exception as exc:
            log(f"解压原生库失败 {os.path.basename(jar)}: {exc}", "warn")
    return count


def version_jar_path(root, name, merged):
    own = os.path.join(root, "versions", name, f"{name}.jar")
    if os.path.exists(own):
        return own
    parent = merged.get("inheritsFrom") or ""
    if parent:
        alt = os.path.join(root, "versions", parent, f"{parent}.jar")
        if os.path.exists(alt):
            return alt
    return own


def build_args(root, name, java_path, ram_mb=4096, username="Steve",
               width=854, height=480, fullscreen=False, log=print):
    vjson = resolve_inherits(root, _read_json(os.path.join(root, "versions", name, f"{name}.json")))
    assets_root = os.path.join(root, "assets")
    aidx = (vjson.get("assetIndex") or {}).get("id") or vjson.get("assets") or "legacy"
    natives_dir = os.path.join(root, "versions", name, "natives")
    cp_entries = [version_jar_path(root, name, vjson)] + classpath_entries(root, vjson)
    cp = os.pathsep.join(cp_entries)

    variables = {
        "natives_directory": natives_dir,
        "launcher_name": "MCDownloader",
        "launcher_version": "1.0",
        "classpath": cp,
        "classpath_separator": os.pathsep,
        "library_directory": os.path.join(root, "libraries"),
        "version_name": name,
        "version_type": vjson.get("type", "release"),
        "game_directory": root,
        "assets_root": assets_root,
        "game_assets": os.path.join(assets_root, "virtual", aidx),
        "assets_index_name": aidx,
        "auth_player_name": username,
        "auth_uuid": "0" * 32,
        "auth_access_token": "0" * 32,
        "auth_session": "-",
        "clientid": "",
        "auth_xuid": "",
        "user_id": "0" * 32,
        "user_type": "legacy",
        "user_properties": "{}",
        "resolution_width": str(width),
        "resolution_height": str(height),
    }

    arguments = vjson.get("arguments") or {}
    jvm_extra = _flatten(arguments.get("jvm"), variables)
    features = {"has_custom_resolution": False, "is_demo_user": False,
                "has_quick_plays_support": False, "is_quick_play_singleplayer": False,
                "is_quick_play_multiplayer": False, "is_quick_play_realms": False}

    jvm_args = [f"-Xmx{int(ram_mb)}M", f"-Xms{min(1024, int(ram_mb))}M"]
    if not any(str(a).startswith("-Djava.library.path=") for a in jvm_extra):
        jvm_args.append("-Djava.library.path=" + natives_dir)
    jvm_args.extend(jvm_extra)

    if arguments.get("game"):
        game_args = _flatten(arguments.get("game"), variables, features)
    else:
        legacy = _sub(vjson.get("minecraftArguments", ""), variables)
        game_args = legacy.split()
        if fullscreen:
            game_args.append("--fullscreen")

    main_class = vjson.get("mainClass")
    return {
        "java": java_path,
        "jvm_args": jvm_args,
        "main_class": main_class,
        "game_args": game_args,
        "classpath": cp,
        "java_major": (vjson.get("javaVersion") or {}).get("majorVersion"),
        "assets_index": aidx,
    }


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fp:
        return json.load(fp)


LAUNCH_TEMPLATE = '''# -*- coding: utf-8 -*-
# 由「MC 下载器」自动生成，可以自己改内存 / 用户名 / 分辨率
import os
import subprocess
import sys

JAVA = {java!r}
GAME_DIR = {root!r}
CLASSPATH = {cp!r}
JVM_ARGS = {jvm!r}
MAIN = {main!r}
GAME_ARGS = {game!r}

def main():
    cmd = [JAVA] + JVM_ARGS + ["-cp", CLASSPATH, MAIN] + GAME_ARGS
    print("启动中，请稍候…")
    try:
        return subprocess.call(cmd, cwd=GAME_DIR)
    except FileNotFoundError:
        print("找不到 Java：", JAVA)
        return 1


if __name__ == "__main__":
    sys.exit(main())
'''


BOOT_TEMPLATE = '''# -*- coding: utf-8 -*-
# 由「MC 下载器」生成：真正干活的是同目录 versions/<版本名>/launch.py
import os
import runpy
import sys

TARGET = {target!r}

if not os.path.exists(TARGET):
    print("找不到启动脚本：", TARGET)
    sys.exit(1)
runpy.run_path(TARGET, run_name="__main__")
'''


def _write_bat(path, body):
    """.bat 里只放 ASCII，避免中文代码页问题；路径一律用 %~dp0 相对引用。"""
    with open(path, "w", encoding="ascii", errors="replace", newline="") as fp:
        fp.write("@echo off\r\n")
        fp.write("cd /d \"%~dp0\"\r\n")
        for line in body:
            fp.write(line + "\r\n")
        fp.write("if errorlevel 1 pause\r\n")


def write_launcher(root, name, java_path, ram_mb=4096, username="Steve", log=print):
    info = build_args(root, name, java_path, ram_mb=ram_mb, username=username, log=log)
    root = os.path.abspath(root)
    vdir = os.path.join(root, "versions", name)
    os.makedirs(vdir, exist_ok=True)

    script = LAUNCH_TEMPLATE.format(
        java=info["java"],
        root=root,
        cp=info["classpath"],
        jvm=info["jvm_args"],
        main=info["main_class"],
        game=info["game_args"],
    )
    py_path = os.path.join(vdir, "launch.py")
    with open(py_path, "w", encoding="utf-8") as fp:
        fp.write(script)

    python = sys.executable or "python"
    try:
        python_ascii = python.encode("ascii")
        runner = f'"{python}"'
    except UnicodeEncodeError:
        python_ascii = b""
        runner = "python"

    # ① 版本目录内的启动器（全相对路径，文件名和内容都不含中文）
    _write_bat(os.path.join(vdir, "启动游戏.bat"), [f'{runner} "launch.py"'])

    # ② 根目录的启动器：经由 start_game.py 间接调用，躲开中文路径
    boot = os.path.join(root, "start_game.py")
    with open(boot, "w", encoding="utf-8") as fp:
        fp.write(BOOT_TEMPLATE.format(target=py_path))
    bat = os.path.join(root, "启动游戏.bat")
    _write_bat(bat, [f'{runner} "start_game.py"'])

    sh = os.path.join(root, "启动游戏.sh")
    with open(sh, "w", encoding="utf-8", newline="\n") as fp:
        fp.write("#!/bin/sh\n")
        fp.write('cd "$(dirname "$0")"\n')
        fp.write(f'exec "{python}" "{py_path}"\n')
    try:
        os.chmod(sh, 0o755)
    except OSError:
        pass
    log(f"已生成启动脚本：{bat}")
    return info
