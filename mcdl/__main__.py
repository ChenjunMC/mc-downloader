"""命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys
import time

from .job import Job, default_name
from . import game, neoforge
from .net import Downloader, Progress
from .sources import build_set


def _ensure_streams():
    """pythonw.exe 没有控制台时 sys.stdout 是 None，直接 print 会崩；
    把输出接到程序目录的 mcdl.log，既不出错也留下排错线索。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = None
    for opener in (
        lambda: open(os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                                  "mcdl.log"), "a", encoding="utf-8", buffering=1),
        lambda: open(os.devnull, "w", encoding="utf-8"),
    ):
        try:
            target = opener()
            break
        except Exception:
            continue
    if target is None:
        return
    if sys.stdout is None:
        sys.stdout = target
    if sys.stderr is None:
        sys.stderr = target


def _setup_console():
    """Windows 控制台默认按本地代码页解码，中文/符号会直接抛 UnicodeEncodeError。
    统一切到 UTF-8，并且解码失败时用 ? 代替，不要因为一行日志崩掉整个程序。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _fatal(message):
    """双击 exe 启动失败时，别让用户对着毫无反应的东西发呆。"""
    print(f"[启动失败] {message}")
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, str(message), "MC 下载器 · 启动失败", 0x10)
    except Exception:
        pass


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def cmd_list(args):
    mirrors = build_set(["bmclapi", "official"], None, True)
    dl = Downloader(Progress(), lambda *a, **k: None, threads=4)
    items = neoforge.list_versions(args.mc, mirrors, dl, include_beta=args.beta)
    if not items:
        print(f"没有找到适配 {args.mc} 的 NeoForge 版本")
        return 1
    print(f"适配 Minecraft {args.mc} 的 NeoForge 版本（共 {len(items)} 个）：")
    for it in items[: args.limit]:
        print(("  " + it["version"]).ljust(24) + ("" if it["stable"] else " [测试版]"))
    return 0


def cmd_install(args):
    sources = [s for s in (args.source or "bmclapi,official").split(",") if s]
    options = {
        "mode": "neoforge" if args.neoforge else "vanilla",
        "mc": args.mc,
        "loader": args.neoforge or "",
        "name": args.name or default_name("neoforge" if args.neoforge else "vanilla", args.mc, args.neoforge),
        "dir": args.dir,
        "sources": sources,
        "fallback": not args.no_fallback,
        "threads": args.threads,
        "ram": args.ram,
        "username": args.username,
        "skip_assets": args.skip_assets,
        "java": args.java or "",
        "make_launcher": not args.no_launcher,
    }
    print(f"安装目录：{os.path.abspath(options['dir'])}")
    print(f"版本名  ：{options['name']}")
    job = Job(options).start()
    try:
        while job.state in ("pending", "running"):
            snap = job.progress.snapshot()
            line = (f"\r[{snap['percent']:5.1f}%] {snap['phase'][:22]:<22} "
                    f"{snap['files_done']}/{snap['files_total']} 个  "
                    f"{_fmt_bytes(snap['bytes_done'])}/{_fmt_bytes(snap['bytes_total'])}  "
                    f"{_fmt_bytes(snap['speed'])}/s")
            sys.stdout.write(line + "\033[K")
            sys.stdout.flush()
            time.sleep(0.5)
    except KeyboardInterrupt:
        job.cancel()
    print()
    if job.state == "done":
        print("[完成]", job.result)
        return 0
    print("[失败]", job.error or job.state)
    return 1


def main(argv=None):
    _ensure_streams()
    _setup_console()
    parser = argparse.ArgumentParser(prog="mcdl", description="Minecraft Java 版下载器（多镜像 / 可换源）")
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="启动网页界面（默认）")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--no-browser", action="store_true")

    p_inst = sub.add_parser("install", help="命令行安装")
    p_inst.add_argument("--mc", required=True, help="Minecraft 版本，例如 1.21.1")
    p_inst.add_argument("--neoforge", default="", help="NeoForge 版本，留空则只装原版")
    p_inst.add_argument("--dir", default=os.path.join(os.path.expanduser("~"), "minecraft"))
    p_inst.add_argument("--name", default="", help="版本名（默认自动生成）")
    p_inst.add_argument("--source", default="bmclapi,official", help="下载源顺序，逗号分隔")
    p_inst.add_argument("--threads", type=int, default=16)
    p_inst.add_argument("--ram", type=int, default=4096)
    p_inst.add_argument("--username", default="Steve")
    p_inst.add_argument("--java", default="")
    p_inst.add_argument("--skip-assets", action="store_true")
    p_inst.add_argument("--no-launcher", action="store_true")
    p_inst.add_argument("--no-fallback", action="store_true")

    p_list = sub.add_parser("list", help="列出 NeoForge 版本")
    p_list.add_argument("--mc", required=True)
    p_list.add_argument("--beta", action="store_true")
    p_list.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)
    if args.cmd == "install":
        return cmd_install(args)
    if args.cmd == "list":
        return cmd_list(args)
    from .server import serve
    port = getattr(args, "port", 8765)
    host = getattr(args, "host", "127.0.0.1")
    try:
        serve(port=port, host=host, open_browser=not getattr(args, "no_browser", False))
    except Exception as exc:
        _fatal(f"{exc}\n\n请关掉所有已打开的 MC 下载器窗口，再重新双击程序。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
