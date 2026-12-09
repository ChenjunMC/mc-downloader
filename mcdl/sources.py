"""下载源（镜像）配置与 URL 改写。

设计要点
--------
官方文件的 URL 是唯一权威来源（版本 JSON、资源索引里写着绝对地址）。
镜像只是"把同一个路径换一个域名"，所以我们不做任何猜测式拼接，
而是对官方 URL 做**前缀改写**，保证路径与哈希完全一致。

BMCLAPI 的路径规范（经实测）：
    https://piston-meta.mojang.com/v1/packages/<sha1>/<name>.json
        -> https://bmclapi2.bangbang93.com/v1/packages/<sha1>/<name>.json
    https://libraries.minecraft.net/<path>
        -> https://bmclapi2.bangbang93.com/libraries/<path>
    https://resources.download.minecraft.net/<h2>/<hash>
        -> https://bmclapi2.bangbang93.com/assets/<h2>/<hash>
    https://maven.neoforged.net/releases/<path>
        -> https://bmclapi2.bangbang93.com/maven/<path>
另外还有两个专用端点（比通用代理更稳）：
    .../version/<id>/json      版本 JSON
    .../version/<id>/client    客户端 jar
"""

from __future__ import annotations

import json
import os

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(APP_DIR, "sources.json")

# BMCLAPI 的改写规则：(官方前缀, 镜像内的相对前缀)
_BMCLAPI_RULES = [
    ("https://piston-meta.mojang.com/", ""),
    ("https://launchermeta.mojang.com/", ""),
    ("https://piston-data.mojang.com/", ""),
    ("https://libraries.minecraft.net/", "libraries/"),
    ("https://resources.download.minecraft.net/", "assets/"),
    ("https://maven.neoforged.net/releases/", "maven/"),
    ("https://maven.minecraftforge.net/", "maven/"),
    ("https://repo1.maven.org/maven2/", "maven/"),
]

BMCLAPI_BASE = "https://bmclapi2.bangbang93.com/"


class Source:
    """一个下载源。"""

    def __init__(self, raw: dict):
        self.id = raw.get("id") or raw.get("name") or "source"
        self.name = raw.get("name") or self.id
        self.note = raw.get("note", "")
        self.identity = bool(raw.get("identity"))          # 官方源：直接用原 URL
        self.manifest = raw.get("manifest") or ""
        self.rewrites = [tuple(x) for x in (raw.get("rewrites") or [])]
        self.overrides = raw.get("overrides") or {}
        # 该源是否被信任用于二进制文件（自定义源默认信任，关掉可只用来取清单）
        self.enabled = bool(raw.get("enabled", True))

    # ---- URL 改写 ----
    def rewrite(self, url: str):
        if self.identity:
            return url
        for prefix, replacement in self.rewrites:
            if url.startswith(prefix):
                rest = url[len(prefix):]
                if replacement and not replacement.endswith("/"):
                    replacement += "/"
                return replacement + rest
        return None

    def override(self, kind: str, **kw):
        tpl = self.overrides.get(kind)
        if not tpl:
            return None
        try:
            return tpl.format(**kw)
        except (KeyError, IndexError):
            return None

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "note": self.note,
            "manifest": self.manifest,
            "identity": self.identity,
        }


OFFICIAL = {
    "id": "official",
    "name": "Mojang 官方源",
    "note": "唯一权威来源，国内直连可能很慢或超时",
    "identity": True,
    "manifest": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    "rewrites": [],
}

BMCLAPI = {
    "id": "bmclapi",
    "name": "BMCLAPI 镜像",
    "note": "bangbang93 维护的公共镜像，覆盖清单/资源/依赖库/NeoForge Maven",
    "manifest": BMCLAPI_BASE + "mc/game/version_manifest_v2.json",
    "rewrites": [[a, (BMCLAPI_BASE + b) if b else BMCLAPI_BASE] for a, b in _BMCLAPI_RULES],
    "overrides": {
        "version_json": BMCLAPI_BASE + "version/{id}/json",
        "client": BMCLAPI_BASE + "version/{id}/client",
    },
}


def make_custom(base: str, name: str = "", sid: str = ""):
    """按 BMCLAPI 路径规范构造一个自定义源。"""
    base = base.strip()
    if not base:
        return None
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    base = base.rstrip("/") + "/"
    sid = sid or ("custom-" + str(abs(hash(base)) % 100000))
    return {
        "id": sid,
        "name": name or base.split("//")[-1].split("/")[0],
        "note": "自定义源（需兼容 BMCLAPI 路径规范）",
        "manifest": base + "mc/game/version_manifest_v2.json",
        "rewrites": [[a, (base + b) if b else base] for a, b in _BMCLAPI_RULES],
        "overrides": {
            "version_json": base + "version/{id}/json",
            "client": base + "version/{id}/client",
        },
    }


def all_sources() -> list:
    """内置源 + sources.json 里用户追加的源。"""
    raw = [BMCLAPI, OFFICIAL]
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as fp:
                extra = json.load(fp)
            for item in extra.get("sources", []):
                if isinstance(item, str):
                    item = make_custom(item)
                if item:
                    raw.append(item)
        except Exception:
            pass
    return [Source(r) for r in raw if r]


def build_set(ids=None, custom_bases=None, allow_official_fallback=True):
    """按用户选择顺序构建下载源集合。"""
    catalog = {s.id: s for s in all_sources()}
    picked = []
    for sid in (ids or []):
        if sid.startswith("custom:") or sid.startswith("http"):
            base = sid.split("custom:", 1)[-1]
            raw = make_custom(base)
            if raw:
                picked.append(Source(raw))
        elif sid in catalog:
            picked.append(catalog[sid])
    for base in (custom_bases or []):
        raw = make_custom(base)
        if raw:
            picked.append(Source(raw))
    if not picked:
        picked = [Source(BMCLAPI), Source(OFFICIAL)]
    return MirrorSet(picked, allow_official_fallback)


class MirrorSet:
    def __init__(self, sources, allow_official_fallback=True):
        self.sources = sources
        self.fallback = allow_official_fallback

    @property
    def primary(self):
        return self.sources[0] if self.sources else Source(OFFICIAL)

    def manifest_urls(self):
        out = []
        for s in self.sources:
            if s.manifest and s.manifest not in out:
                out.append(s.manifest)
        if self.fallback and OFFICIAL["manifest"] not in out:
            out.append(OFFICIAL["manifest"])
        return out

    def urls(self, url: str, kind: str = "", **kw) -> list:
        """给一个官方 URL，返回按顺序尝试的候选列表。"""
        out = []
        for s in self.sources:
            cand = s.override(kind, **kw) if kind else None
            if not cand:
                cand = s.rewrite(url)
            if cand and cand not in out:
                out.append(cand)
        if self.fallback and url and url not in out:
            out.append(url)
        if not out and url:
            out.append(url)
        return out

    def describe(self):
        return " → ".join(s.name for s in self.sources) + (" → 官方兜底" if self.fallback else "")
