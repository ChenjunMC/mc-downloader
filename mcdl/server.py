"""本地 Web 服务（只用标准库，零依赖）。

启动后浏览器打开 http://127.0.0.1:8765 即可。
"""

from __future__ import annotations

import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import game, java, neoforge
from .job import Job, default_name, safe_name
from .net import Downloader, Progress
from .sources import all_sources, build_set

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
STATE = {"job": None, "lock": threading.Lock()}
VERSION_CACHE = {"at": 0, "data": None}


# --------------------------------------------------------------------------- #
#  辅助
# --------------------------------------------------------------------------- #
def default_minecraft_dir():
    """默认装到各平台的标准 .minecraft 位置，这样 HMCL / PCL / 官方启动器
    不需要任何设置就能直接看到新装的版本。"""
    home = os.path.expanduser("~")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, ".minecraft")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "minecraft")
    return os.path.join(home, ".minecraft")


def drive_list():
    if os.name != "nt":
        return []
    out = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        if os.path.exists(root):
            out.append(root)
    return out


def list_dirs(path):
    path = os.path.expanduser(path or "")
    if not path:
        path = default_minecraft_dir()
    if os.name == "nt" and len(path) == 2 and path[1] == ":":
        path += "\\"
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        parent = os.path.dirname(path)
        if os.path.isdir(parent):
            path = parent
        else:
            path = os.path.expanduser("~")
    try:
        entries = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir() and not e.name.startswith("."):
                        entries.append({"name": e.name, "path": e.path})
                except OSError:
                    continue
        entries.sort(key=lambda x: x["name"].lower())
    except OSError:
        entries = []
    parent = os.path.dirname(path.rstrip("\\/")) or path
    if parent == path:
        parent = ""
    return {
        "path": path,
        "parent": parent,
        "dirs": entries[:400],
        "drives": drive_list(),
        "is_windows": os.name == "nt",
    }


def quick_dirs():
    home = os.path.expanduser("~")
    items = [
        {"name": "官方启动器目录", "path": default_minecraft_dir()},
        {"name": "用户目录", "path": home},
        {"name": "桌面", "path": os.path.join(home, "Desktop")},
        {"name": "D 盘", "path": "D:\\"},
    ]
    if os.name != "nt":
        items = [
            {"name": "原版目录", "path": default_minecraft_dir()},
            {"name": "用户目录", "path": home},
            {"name": "根目录", "path": "/"},
        ]
    return [x for x in items if os.path.isdir(x["path"])]


def fetch_versions(force=False):
    now = time.time()
    if not force and VERSION_CACHE["data"] and now - VERSION_CACHE["at"] < 600:
        return VERSION_CACHE["data"]
    prog = Progress()
    mirrors = build_set(["bmclapi", "official"], None, True)
    dl = Downloader(prog, lambda *a, **k: None, threads=4)
    data = game.manifest(mirrors, dl, force=force)
    versions = [
        {"id": v["id"], "type": v.get("type"), "time": v.get("releaseTime", "")[:10]}
        for v in data.get("versions", [])
        if v.get("type") in ("release", "snapshot", "old_beta", "old_alpha")
    ]
    VERSION_CACHE.update({"at": now, "data": versions})
    return versions


def fetch_neoforge(mc, include_beta=False):
    prog = Progress()
    mirrors = build_set(["bmclapi", "official"], None, True)
    dl = Downloader(prog, lambda *a, **k: None, threads=4)
    return neoforge.list_versions(mc, mirrors, dl, include_beta=include_beta)


def ping_sources(ids):
    results = []
    prog = Progress()
    sources = build_set(ids, None, False)
    for src in sources.sources:
        t0 = time.time()
        ok, error = False, ""
        try:
            url = src.manifest
            req = urllib.request.Request(url, headers={"User-Agent": "MCDownloader/1.0",
                                                       "Range": "bytes=0-4095"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read(4096)
                ok = resp.status in (200, 206)
        except Exception as exc:
            error = str(exc)[:80]
        results.append({"id": src.id, "name": src.name, "ok": ok,
                        "ms": int((time.time() - t0) * 1000), "error": error})
    return results


def open_in_explorer(path):
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(path):
        raise RuntimeError("目录不存在")
    if os.name == "nt":
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# --------------------------------------------------------------------------- #
#  HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "MCDownloader/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音
        pass

    # ---- 工具 ----
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---- 路由 ----
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self._serve_file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
            if path == "/api/info":
                return self._send(200, {
                    "app": "mcdl",
                    "platform": platform.platform(),
                    "python": sys.version.split()[0],
                    "default_dir": default_minecraft_dir(),
                    "sources": [s.to_dict() for s in all_sources()],
                    "java": java.list_all(),
                    "is_windows": os.name == "nt",
                    "defaults": {
                        "threads": 16,
                        "ram": 4096,
                        "username": "Steve",
                    },
                })
            if path == "/api/versions":
                force = query.get("force", ["0"])[0] == "1"
                return self._send(200, {"versions": fetch_versions(force)})
            if path == "/api/neoforge":
                mc = (query.get("mc") or [""])[0]
                beta = (query.get("beta") or ["0"])[0] == "1"
                if not mc:
                    return self._send(400, {"error": "缺少 mc 参数"})
                return self._send(200, {"versions": fetch_neoforge(mc, beta)})
            if path == "/api/dirs":
                return self._send(200, list_dirs((query.get("path") or [""])[0]))
            if path == "/api/quick":
                return self._send(200, {"items": quick_dirs()})
            if path == "/api/status":
                job = STATE["job"]
                if not job:
                    return self._send(200, {"state": "idle"})
                return self._send(200, job.snapshot())
            if path == "/api/ping":
                ids = [x for x in (query.get("ids") or ["bmclapi,official"])[0].split(",") if x]
                return self._send(200, {"results": ping_sources(ids)})
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/start":
                return self._start(self._json_body())
            if path == "/api/shutdown":
                self._send(200, {"ok": True})
                threading.Thread(target=_shutdown, daemon=True).start()
                return
            if path == "/api/cancel":
                job = STATE["job"]
                if job:
                    job.cancel()
                return self._send(200, {"ok": True})
            if path == "/api/open":
                data = self._json_body()
                open_in_explorer(data.get("path") or "")
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    def _serve_file(self, file_path, ctype):
        if not os.path.exists(file_path):
            return self._send(404, "缺少文件：" + file_path, "text/plain; charset=utf-8")
        with open(file_path, "rb") as fp:
            data = fp.read()
        self._send(200, data, ctype)

    def _start(self, data):
        with STATE["lock"]:
            job = STATE["job"]
            if job and job.state == "running":
                return self._send(409, {"error": "已有任务在运行，请先取消"})
            mode = data.get("mode", "vanilla")
            mc = (data.get("mc") or "").strip()
            if not mc:
                return self._send(400, {"error": "请选择 Minecraft 版本"})
            loader = (data.get("loader") or "").strip()
            if mode == "neoforge" and not loader:
                return self._send(400, {"error": "请选择 NeoForge 版本"})
            name = safe_name(data.get("name") or default_name(mode, mc, loader))
            options = {
                "mode": mode,
                "mc": mc,
                "loader": loader,
                "name": name,
                "dir": data.get("dir") or default_minecraft_dir(),
                "sources": data.get("sources") or ["bmclapi", "official"],
                "custom_sources": data.get("custom_sources") or [],
                "fallback": bool(data.get("fallback", True)),
                "threads": int(data.get("threads") or 16),
                "ram": int(data.get("ram") or 4096),
                "username": data.get("username") or "Steve",
                "skip_assets": bool(data.get("skip_assets", False)),
                "java": data.get("java") or "",
                "make_launcher": bool(data.get("make_launcher", True)),
            }
            job = Job(options)
            STATE["job"] = job
        job.start()
        return self._send(200, {"ok": True, "id": job.id, "name": name})


def _probe_instance(host, port, timeout=0.8):
    """探测某个端口上跑的是不是本程序（而不是别的软件）。"""
    try:
        req = urllib.request.Request(f"http://{host}:{port}/api/info",
                                     headers={"User-Agent": "mcdl"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return data.get("app") == "mcdl"
    except Exception:
        return False


def _shutdown():
    time.sleep(0.35)
    job = STATE.get("job")
    if job:
        try:
            job.cancel()
        except Exception:
            pass
    httpd = STATE.get("httpd")
    if httpd:
        try:
            httpd.shutdown()
        except Exception:
            pass
    time.sleep(0.6)
    os._exit(0)


def serve(port=8765, host="127.0.0.1", open_browser=True):
    # 已经有实例在跑（比如用户又双击了一次 exe）：只把浏览器叫起来，不重复开进程
    for p in range(port, port + 6):
        if _probe_instance(host, p):
            url = f"http://{host}:{p}"
            print(f"\n  MC 下载器已经在运行：{url}")
            print("  直接打开浏览器即可，不用重复启动\n")
            if open_browser:
                webbrowser.open(url)
            return

    last_error = None
    for candidate in range(port, port + 20):
        try:
            httpd = ThreadingHTTPServer((host, candidate), Handler)
        except OSError as exc:
            last_error = exc
            continue
        STATE["httpd"] = httpd
        url = f"http://{host}:{candidate}"
        print(f"\n  MC 下载器已启动：{url}")
        print("  用完点网页右上角的「退出程序」即可关闭\n")
        if open_browser:
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("已退出")
        finally:
            httpd.server_close()
        return
    raise RuntimeError(f"端口被占用：{last_error}")
