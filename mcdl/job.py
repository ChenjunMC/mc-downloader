"""安装任务编排：把"下载 + 安装 + 生成启动脚本"串起来，并对外暴露进度。"""

from __future__ import annotations

import os
import re
import threading
import time
import traceback

from . import game, launch, neoforge
from .java import pick as pick_java
from .net import Cancelled, Downloader, Progress
from .sources import build_set

BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_name(name: str):
    name = BAD_CHARS.sub("_", (name or "").strip()).strip(". ")
    return name[:64]


def default_name(mode, mc, loader):
    if mode == "neoforge" and loader:
        return f"{mc}-neoforge-{loader}"
    return mc


class Job:
    """一次安装任务。同一时间只跑一个。"""

    def __init__(self, options, console=True):
        self.options = options
        self.console = console
        self.id = str(int(time.time() * 1000))
        self.state = "pending"          # pending / running / done / error / cancelled
        self.error = ""
        self.result = {}
        self.logs = []
        self._log_seq = 0
        self._log_lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.progress = Progress()
        self.thread = None
        self.started_at = time.time()

    # ---------------- 日志 ----------------
    def log(self, message, level="info"):
        with self._log_lock:
            self._log_seq += 1
            line = {"seq": self._log_seq, "t": time.strftime("%H:%M:%S"),
                    "level": level, "msg": str(message)}
            self.logs.append(line)
            if len(self.logs) > 800:
                del self.logs[:200]
        if self.console:
            print(f"\n[{line['t']}] {message}")

    # ---------------- 生命周期 ----------------
    def start(self):
        self.state = "running"
        self.progress.start()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def cancel(self):
        self.cancel_event.set()
        self.state = "cancelled"
        self.log("已请求取消…", "warn")

    def _run(self):
        o = self.options
        try:
            root = os.path.abspath(o["dir"])
            os.makedirs(root, exist_ok=True)
            mirrors = build_set(o.get("sources"), o.get("custom_sources"), o.get("fallback", True))
            self.log(f"下载源：{mirrors.describe()}")
            self.log(f"安装目录：{root}")

            threads = int(o.get("threads") or 16)
            dl = Downloader(self.progress, self.log, threads=threads, cancel=self.cancel_event)

            mc = o["mc"]
            mode = o.get("mode", "vanilla")
            name = safe_name(o.get("name") or default_name(mode, mc, o.get("loader")))
            if not name:
                raise RuntimeError("版本名不能为空")

            if mode == "neoforge":
                if name == mc:
                    raise RuntimeError("版本名不能和原版版本号相同（会覆盖原版文件），请换一个名字")
                core_win, asset_win, nf_win = (0.0, 0.16), (0.16, 0.55), (0.55, 0.97)
            else:
                core_win, asset_win, nf_win = (0.0, 0.35), (0.35, 0.95), None

            self.log(f"① 安装原版 {mc}（客户端 + 依赖库 + 资源）")
            game.install_vanilla(
                root, mc, mirrors, dl, self.progress, self.log,
                core_window=core_win, assets_window=asset_win,
                skip_assets=bool(o.get("skip_assets")),
            )

            if mode == "neoforge":
                self.log(f"② 安装 NeoForge {o.get('loader')} → 版本名「{name}」")
                neoforge.install(
                    root, mc, o["loader"], name, mirrors, dl, self.progress, self.log,
                    window=nf_win, java_path=o.get("java") or None,
                )
                target_version = name
            else:
                target_version = mc
                if name != mc:
                    target_version = self._clone_version(root, mc, name)

            if o.get("make_launcher", True):
                self.log("③ 生成启动脚本")
                vjson = game.resolve_inherits(root, game.read_version_json(root, target_version))
                need = int((vjson.get("javaVersion") or {}).get("majorVersion") or 8)
                java = pick_java(min_major=need, preferred=o.get("java") or None)
                if java:
                    extracted = launch.extract_natives(root, vjson, target_version, self.log)
                    if extracted:
                        self.log(f"已解压 {extracted} 个原生库文件")
                    launch.write_launcher(root, target_version, java["path"],
                                          ram_mb=int(o.get("ram") or 4096),
                                          username=o.get("username") or "Steve",
                                          log=self.log)
                    self.log(f"游戏需要 Java {need}，已找到 Java {java['major']}：{java['path']}")
                else:
                    self.log(f"没找到 Java {need}，已跳过启动脚本（文件都已下好，可用其他启动器直接开）", "warn")

            self.progress.set_phase("全部完成", (1.0, 1.0), keep=True)
            self.state = "done"
            self.result = {"dir": root, "version": target_version}
            self.log("全部完成，可以开游戏了", "ok")
        except Cancelled:
            self.state = "cancelled"
            self.log("任务已取消", "warn")
        except Exception as exc:
            self.state = "error"
            self.error = str(exc)
            self.log(f"失败：{exc}", "error")
            self.log(traceback.format_exc(), "error")
        finally:
            self.progress.stop()

    def _clone_version(self, root, src, name):
        """原版换个版本名（复制 json + jar）。"""
        import json
        import shutil
        src_dir = os.path.join(root, "versions", src)
        dst_dir = os.path.join(root, "versions", name)
        os.makedirs(dst_dir, exist_ok=True)
        with open(os.path.join(src_dir, f"{src}.json"), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        data["id"] = name
        with open(os.path.join(dst_dir, f"{name}.json"), "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
        src_jar = os.path.join(src_dir, f"{src}.jar")
        dst_jar = os.path.join(dst_dir, f"{name}.jar")
        if os.path.exists(src_jar) and not os.path.exists(dst_jar):
            try:
                os.link(src_jar, dst_jar)
            except OSError:
                shutil.copyfile(src_jar, dst_jar)
        return name

    # ---------------- 快照 ----------------
    def snapshot(self, tail=60):
        with self._log_lock:
            logs = self.logs[-tail:]
        snap = self.progress.snapshot()
        o = self.options
        snap.update({
            "id": self.id,
            "state": self.state,
            "options": {
                "mode": o.get("mode"),
                "mc": o.get("mc"),
                "loader": o.get("loader"),
                "name": o.get("name"),
                "dir": os.path.abspath(o.get("dir") or ""),
            },
            "error": self.error,
            "result": self.result,
            "logs": logs,
            "elapsed": int(time.time() - self.started_at),
        })
        return snap
