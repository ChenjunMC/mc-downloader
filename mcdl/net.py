"""下载引擎：多源回退 / 断点续传 / 并发 / 哈希校验 / 卡死检测。

针对"卡在 95%"这类问题的做法：
  1. 每个文件都有多个候选 URL，按源顺序轮换；某个源 404 立刻换源，超时/断流则重试。
  2. 单文件带 Range 断点续传，重试时从已下载的字节继续，不会从头再来。
  3. socket 读超时 20s —— 连接"假死"时不会无限等待，而是断开换源。
  4. 并发 16 路，把几千个小文件排队下载，进度条按真实字节数推进。
  5. 边下边算 SHA-1，损坏文件自动重下。
"""

from __future__ import annotations

import hashlib
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.parse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

UA = "MCDownloader/1.0 (github.com/local; python-urllib)"


# --------------------------------------------------------------------------- #
#  进度
# --------------------------------------------------------------------------- #
class Progress:
    def __init__(self):
        self.lock = threading.Lock()
        self.phase = "准备中"
        self.window = (0.0, 1.0)          # 当前阶段占总进度的区间
        self.files_total = 0
        self.files_done = 0
        self.files_skipped = 0
        self.bytes_total = 0
        self.bytes_done = 0
        self.speed = 0.0
        self.active = {}                   # label -> (done, total)
        self.failed = []
        self.started = time.time()
        self._history = deque(maxlen=40)   # (时间, 累计字节)
        self._stop = threading.Event()
        self._thread = None

    # -- 生命周期 --
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.5)

    def _loop(self):
        """每 0.4 秒采样一次，用最近约 3 秒的窗口算速度（比瞬时值稳得多）。"""
        while not self._stop.wait(0.4):
            with self.lock:
                now = time.time()
                self._history.append((now, self.bytes_done))
                while len(self._history) > 2 and now - self._history[0][0] > 3.0:
                    self._history.popleft()
                if len(self._history) >= 3:
                    t0, b0 = self._history[0]
                    dt = max(0.2, now - t0)
                    self.speed = max(0.0, (self.bytes_done - b0) / dt)

    # -- 阶段 --
    def set_phase(self, text, window=None, keep=False):
        with self.lock:
            self.phase = text
            if window:
                self.window = window
            if keep:
                return
            self.files_total = 0
            self.files_done = 0
            self.files_skipped = 0
            self.bytes_total = 0
            self.bytes_done = 0
            self.active.clear()
            self._history.clear()
            self.speed = 0.0

    def add_tasks(self, tasks):
        with self.lock:
            self.files_total += len(tasks)
            for t in tasks:
                self.bytes_total += max(0, t.size or 0)

    # -- 计数 --
    def file_begin(self, task):
        with self.lock:
            self.active[task.label or os.path.basename(task.dest)] = (0, task.size or 0)

    def file_end(self, task, ok, cached=False, err=None):
        with self.lock:
            self.active.pop(task.label or os.path.basename(task.dest), None)
            self.files_done += 1
            if cached:
                self.files_skipped += 1
                self.bytes_done += max(0, task.size or 0)
            elif ok:
                pass
            else:
                self.failed.append({"file": task.label or task.dest, "error": str(err)[:200]})

    def add_bytes(self, n, task=None):
        with self.lock:
            self.bytes_done += n
            if task is not None:
                key = task.label or os.path.basename(task.dest)
                cur = self.active.get(key)
                if cur is not None:
                    self.active[key] = (cur[0] + n, cur[1])

    def note_bytes_total(self, n):
        with self.lock:
            self.bytes_total += n

    # -- 快照 --
    def snapshot(self):
        with self.lock:
            start, end = self.window
            if self.bytes_total > 0:
                frac = min(1.0, self.bytes_done / self.bytes_total)
            elif self.files_total > 0:
                frac = min(1.0, self.files_done / self.files_total)
            else:
                frac = 0.0
            pct = start * 100 + (end - start) * 100 * frac
            eta = None
            if self.speed > 1024 and self.bytes_total > self.bytes_done:
                eta = int((self.bytes_total - self.bytes_done) / self.speed)
            act = sorted(self.active.items(), key=lambda kv: -kv[1][1])[:6]
            return {
                "phase": self.phase,
                "percent": round(min(100.0, max(0.0, pct)), 2),
                "bytes_done": self.bytes_done,
                "bytes_total": self.bytes_total,
                "files_done": self.files_done,
                "files_total": self.files_total,
                "files_skipped": self.files_skipped,
                "speed": round(self.speed, 1),
                "eta": eta,
                "elapsed": int(time.time() - self.started),
                "active": [{"name": k, "done": v[0], "total": v[1]} for k, v in act],
                "failed_count": len(self.failed),
            }


# --------------------------------------------------------------------------- #
#  HTTP
# --------------------------------------------------------------------------- #
class Cancelled(Exception):
    pass


class SlowSource(IOError):
    """当前源慢得离谱，换下一个（保留 .part 以便续传）。"""


class Task:
    __slots__ = ("dest", "urls", "sha1", "size", "label", "kind")

    def __init__(self, dest, urls, sha1="", size=0, label="", kind=""):
        self.dest = dest
        self.urls = [u for u in urls if u]
        self.sha1 = (sha1 or "").lower()
        self.size = int(size or 0)
        self.label = label or os.path.basename(dest)
        self.kind = kind

    def __repr__(self):
        return f"<Task {self.label} {len(self.urls)}urls>"


class Fetcher:
    """带连接复用与重定向处理的 HTTP 客户端（线程内复用连接）。"""

    def __init__(self, timeout=20, cancel: threading.Event | None = None):
        self.timeout = timeout
        self.cancel = cancel or threading.Event()
        self.ctx = ssl.create_default_context()
        self._local = threading.local()

    # -- 连接池（线程本地） --
    def _pool(self):
        pool = getattr(self._local, "pool", None)
        if pool is None:
            pool = self._local.pool = {}
        return pool

    def _conn(self, scheme, netloc):
        pool = self._pool()
        key = (scheme, netloc)
        conn = pool.get(key)
        if conn is None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(netloc, timeout=self.timeout, context=self.ctx)
            else:
                conn = http.client.HTTPConnection(netloc, timeout=self.timeout)
            pool[key] = conn
        return conn

    def drop(self, scheme, netloc):
        conn = self._pool().pop((scheme, netloc), None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        for conn in list(self._pool().values()):
            try:
                conn.close()
            except Exception:
                pass
        self._pool().clear()

    def open(self, url, headers=None, method="GET", max_redirect=6):
        """返回 (resp, scheme, netloc, final_url)。"""
        hdrs = {"User-Agent": UA, "Accept-Encoding": "identity", "Connection": "keep-alive"}
        if headers:
            hdrs.update(headers)
        for _ in range(max_redirect):
            if self.cancel.is_set():
                raise Cancelled()
            u = urllib.parse.urlsplit(url)
            scheme = u.scheme or "https"
            netloc = u.netloc
            path = (u.path or "/") + (("?" + u.query) if u.query else "")
            conn = self._conn(scheme, netloc)
            try:
                conn.request(method, path, headers=hdrs)
                resp = conn.getresponse()
            except Exception:
                self.drop(scheme, netloc)
                raise
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                try:
                    resp.read()
                except Exception:
                    pass
                if resp.will_close:
                    self.drop(scheme, netloc)
                if not loc:
                    raise IOError(f"HTTP {resp.status} 但缺少 Location")
                url = urllib.parse.urljoin(url, loc)
                continue
            return resp, scheme, netloc, url
        raise IOError("重定向次数过多")


# --------------------------------------------------------------------------- #
#  下载器
# --------------------------------------------------------------------------- #
class Downloader:
    def __init__(self, progress: Progress, log=print, threads=16, timeout=20,
                 cancel: threading.Event | None = None, attempts_per_url=2,
                 min_rate=40 * 1024, slow_after=6.0):
        self.progress = progress
        self.log = log
        self.threads = max(1, int(threads))
        self.timeout = timeout
        self.cancel = cancel or threading.Event()
        self.attempts_per_url = attempts_per_url
        self.min_rate = min_rate          # 低于这个速度就认为该源不行（字节/秒）
        self.slow_after = slow_after      # 至少观察这么多秒才判断
        self._fetcher = Fetcher(timeout=timeout, cancel=self.cancel)

    # ---------- 单个文件 ----------
    def _stream(self, url, part, task, check_slow=False):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if task.size and have > task.size:
            os.remove(part)
            have = 0
        headers = {}
        if have:
            headers["Range"] = f"bytes={have}-"
        resp, scheme, netloc, final = self._fetcher.open(url, headers=headers)
        try:
            if resp.status == 206 and have:
                mode = "ab"
            elif resp.status == 200:
                if have:
                    have = 0
                mode = "wb"
            elif resp.status == 416:
                # 已经下全了，交给上层校验
                if task.size and have == task.size:
                    return
                if os.path.exists(part):
                    os.remove(part)
                raise IOError("HTTP 416（继续位置无效，已重新开始）")
            else:
                raise IOError(f"HTTP {resp.status}")

            os.makedirs(os.path.dirname(part), exist_ok=True)
            started = time.time()
            got = 0
            with open(part, mode) as fp:
                while True:
                    if self.cancel.is_set():
                        raise Cancelled()
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fp.write(chunk)
                    got += len(chunk)
                    self.progress.add_bytes(len(chunk), task)
                    # 慢速检测：大文件下得太慢就果断换源，别在这儿干等
                    elapsed = time.time() - started
                    if check_slow and elapsed >= self.slow_after and self.min_rate > 0:
                        rate = got / elapsed
                        left = (task.size - have - got) if task.size else None
                        if rate < self.min_rate and (left is None or left > 262144):
                            raise SlowSource(
                                f"{rate / 1024:.0f}KB/s，低于 {self.min_rate / 1024:.0f}KB/s，换源")
            if resp.will_close:
                self._fetcher.drop(scheme, netloc)
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _verify(self, path, sha1):
        if not sha1:
            return True
        h = hashlib.sha1()
        with open(path, "rb") as fp:
            for chunk in iter(lambda: fp.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest().lower() == sha1

    def _try_urls(self, task, part, urls, check_slow, holder):
        """依次尝试候选 URL；成功返回 True。"""
        for url in urls:
            for attempt in range(self.attempts_per_url):
                if self.cancel.is_set():
                    raise Cancelled()
                try:
                    self._stream(url, part, task, check_slow=check_slow)
                    size = os.path.getsize(part)
                    if task.size and size != task.size:
                        os.remove(part)
                        raise IOError(f"文件大小不符（{size} != {task.size}）")
                    if not self._verify(part, task.sha1):
                        os.remove(part)
                        raise IOError("SHA-1 校验失败")
                    os.replace(part, task.dest)
                    return True
                except Cancelled:
                    raise
                except SlowSource as exc:
                    holder[0] = exc
                    if check_slow:
                        self.log(f"  ↓ {task.label}：{exc}", "warn")
                        break            # 换下一个源
                except (OSError, http.client.HTTPException, socket.timeout) as exc:
                    holder[0] = exc
                    # 404/403 说明这个源根本没这个文件，直接换源
                    if "HTTP 404" in str(exc) or "HTTP 403" in str(exc):
                        break
                    time.sleep(0.5 + 1.0 * attempt)
        return False

    def download_one(self, task: Task):
        """返回 'ok' / 'cached'；失败抛异常。"""
        dest = task.dest
        if os.path.exists(dest):
            if task.size and os.path.getsize(dest) != task.size:
                os.remove(dest)
            elif self._verify(dest, task.sha1):
                self.progress.file_end(task, ok=True, cached=True)
                return "cached"
            else:
                os.remove(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        part = dest + ".part"
        if os.path.exists(part) and task.size and os.path.getsize(part) == task.size:
            if self._verify(part, task.sha1):
                os.replace(part, dest)
                self.progress.file_end(task, ok=True, cached=True)
                return "cached"

        self.progress.file_begin(task)
        holder = [None]
        try:
            # 第一轮：慢就换源（专治 95% 卡住）
            ok = self._try_urls(task, part, task.urls, True, holder)
            if not ok and not self.cancel.is_set():
                # 第二轮：所有源都慢，那就认了，慢慢下完也不要失败
                if holder[0] is not None:
                    self.log(f"  ↻ {task.label}：所有源都偏慢，改用最慢也让下完的模式重试", "warn")
                ok = self._try_urls(task, part, task.urls, False, holder)
            if not ok:
                raise IOError(f"所有源均失败：{holder[0]}")
            return "ok"
        finally:
            self.progress.file_end(task, ok=os.path.exists(dest),
                                   cached=False, err=holder[0] if not os.path.exists(dest) else None)

    # ---------- 批量 ----------
    def run(self, tasks, label=""):
        tasks = [t for t in tasks if t]
        if not tasks:
            return []
        self.progress.add_tasks(tasks)
        errors = []
        done_before = 0
        self.log(f"开始下载 {len(tasks)} 个文件（{self.threads} 线程，{label}）")
        with ThreadPoolExecutor(max_workers=self.threads) as pool:
            futures = {pool.submit(self._safe, t): t for t in tasks}
            for fut in as_completed(futures):
                task = futures[fut]
                try:
                    state = fut.result()
                    if state == "cached":
                        done_before += 1
                except Cancelled:
                    raise
                except Exception as exc:
                    errors.append((task, exc))
        if done_before:
            self.log(f"  {done_before} 个文件已存在且校验通过，跳过")
        if errors:
            for task, exc in errors[:8]:
                self.log(f"  [失败] {task.label}: {exc}", "error")
            self.log(f"共 {len(errors)} 个文件下载失败", "error")
        else:
            self.log(f"  {label} 下载完成", "ok")
        return errors

    def _safe(self, task):
        try:
            return self.download_one(task)
        except Cancelled:
            raise
        except Exception:
            raise

    # ---------- 小文件直读 ----------
    def get_bytes(self, urls, retries=3, timeout_note=""):
        last = None
        for url in urls:
            for attempt in range(retries):
                if self.cancel.is_set():
                    raise Cancelled()
                try:
                    resp, scheme, netloc, final = self._fetcher.open(url)
                    try:
                        if resp.status != 200:
                            raise IOError(f"HTTP {resp.status}")
                        data = resp.read()
                    finally:
                        try:
                            resp.close()
                        except Exception:
                            pass
                    if final != url:
                        pass
                    return data
                except Cancelled:
                    raise
                except Exception as exc:
                    last = exc
                    if "HTTP 404" in str(exc):
                        break
                    time.sleep(0.6 * (attempt + 1))
        raise IOError(f"无法获取 {timeout_note or urls[0]}：{last}")

    def get_json(self, urls, note=""):
        import json
        return json.loads(self.get_bytes(urls, timeout_note=note).decode("utf-8", "replace"))

    def get_text(self, urls, note=""):
        return self.get_bytes(urls, timeout_note=note).decode("utf-8", "replace")
