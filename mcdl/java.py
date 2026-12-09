"""Java 运行时探测。"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys

_CACHE = {}
_EXE = "java.exe" if os.name == "nt" else "java"


def _run_version(path):
    if path in _CACHE:
        return _CACHE[path]
    major = None
    try:
        flags = 0
        if os.name == "nt":
            flags = 0x08000000  # CREATE_NO_WINDOW
        out = subprocess.run([path, "-version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=15, creationflags=flags)
        text = out.stdout.decode("utf-8", "replace")
        m = re.search(r'version "(\d+)(?:\.(\d+))?', text)
        if m:
            major = int(m.group(1))
            if major == 1 and m.group(2):
                major = int(m.group(2))
    except Exception:
        major = None
    _CACHE[path] = major
    return major


def _win_candidates():
    out = []
    roots = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Java"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Eclipse Adoptium"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Zulu"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Java"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
        os.path.join(os.environ.get("USERPROFILE", ""), ".jdks"),
    ]
    for root in roots:
        if root and os.path.isdir(root):
            for pat in ("*/bin/java.exe", "*/*/bin/java.exe", "jdk*/bin/java.exe"):
                out.extend(sorted(glob.glob(os.path.join(root, pat))))
    # 官方启动器自带的运行时
    mc = os.path.join(os.environ.get("APPDATA", ""), ".minecraft", "runtime")
    if os.path.isdir(mc):
        out.extend(sorted(glob.glob(os.path.join(mc, "*", "*", "bin", "java.exe"))))
    return out


def candidates():
    out = []
    if os.environ.get("JAVA_HOME"):
        out.append(os.path.join(os.environ["JAVA_HOME"], "bin", _EXE))
    found = shutil.which("java")
    if found:
        out.append(found)
    if os.name == "nt":
        out.extend(_win_candidates())
    else:
        for root in ("/usr/lib/jvm", "/opt/java", "/opt/jdk", os.path.expanduser("~/.sdkman/candidates/java")):
            if os.path.isdir(root):
                out.extend(sorted(glob.glob(os.path.join(root, "*", "bin", "java"))))
        out.extend(["/usr/bin/java", "/usr/local/bin/java"])
    if sys.platform == "darwin":
        out.extend(sorted(glob.glob("/Library/Java/JavaVirtualMachines/*/Contents/Home/bin/java")))
    seen, uniq = set(), []
    for p in out:
        if p and os.path.exists(p) and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def list_all():
    result = []
    for path in candidates():
        major = _run_version(path)
        if major:
            result.append({"path": path, "major": major})
    result.sort(key=lambda x: -x["major"])
    return result


def pick(min_major=None, preferred=None):
    """挑一个满足最低版本要求的 Java，找不到就返回 None。"""
    if preferred:
        if os.path.isdir(preferred):
            for name in (_EXE,):
                p = os.path.join(preferred, "bin", name)
                if os.path.exists(p):
                    preferred = p
                    break
        if os.path.exists(preferred):
            major = _run_version(preferred)
            if major and (min_major is None or major >= min_major):
                return {"path": preferred, "major": major}
    best = None
    for item in list_all():
        if min_major is None or item["major"] >= min_major:
            if best is None or item["major"] < best["major"]:
                best = item
    return best
