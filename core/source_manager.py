"""音源回退链 + 歌词获取。

内置 vendor 解析（依赖 Cookie、受会员音质限制）失败时，按顺序尝试备用音源：

1. 外部 NeteaseCloudMusicApi（配置 sources.ncm_api_base）
2. Meting 镜像（配置 sources.meting_api）
3. 网易云官方外链（配置 sources.outer_enabled）

回退顺序与接口调用方式参考 astrbot_plugin_tzyc_music（MIT，uuutt2023）的多音源
回退策略（内置 API → 外部 API → 网页音源 → Meting 镜像 → 官方外链）。本模块是
**独立实现**，不 import 该插件任何模块，也不复制其代码；歌词接口同样采用
NeteaseCloudMusicApi 的 /lyric（lrc + tlyric）。

所有音源默认关闭（配置留空即不启用），因此升级后行为与之前完全一致；
只有显式配置了回退音源，主音源失败时才会走回退链。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

from .logger import d, i, w

# 网易云官方外链兜底（只对非 VIP 歌曲有效）
OUTER_URL_TEMPLATE = "https://music.163.com/song/media/outer/url?id={song_id}.mp3"


@dataclass
class SourceResult:
    """一个备用音源解析出来的结果。"""

    url: str
    fmt: str = ""
    size: int = 0
    level: str = ""
    name: str = ""
    artists: list[str] = field(default_factory=list)
    album: str = ""
    pic_url: str = ""
    lyric: Optional[str] = None
    tlyric: Optional[str] = None
    label: str = ""

    @property
    def source_detail(self) -> str:
        return self.label


class SourceManager:
    """按配置顺序尝试备用音源，并提供歌词获取。"""

    def __init__(self, cfg, session=None):
        self.cfg = cfg
        self.session = session
        sources_cfg = getattr(cfg, "sources", None)
        self.api_base = str(getattr(sources_cfg, "ncm_api_base", "") or "").strip()
        self.meting_api = str(getattr(sources_cfg, "meting_api", "") or "").strip()
        self.outer_enabled = bool(getattr(sources_cfg, "outer_enabled", False))
        self.timeout = max(3, int(getattr(sources_cfg, "api_timeout", 15) or 15))
        self.cookie = str(getattr(cfg.cookies, "netease_cookie", "") or "").strip()
        self.last_trace: list[str] = []
        self.last_used: str = ""
        self.last_error: str = ""

    # ---------- 状态 ----------

    def set_session(self, session) -> None:
        self.session = session

    @property
    def enabled(self) -> bool:
        return bool(self.api_base or self.meting_api or self.outer_enabled)

    def describe(self) -> dict:
        """给 WebUI 用的音源状态快照。"""
        return {
            "enabled": self.enabled,
            "api_base": self.api_base,
            "meting_api": self.meting_api,
            "outer_enabled": self.outer_enabled,
            "timeout": self.timeout,
            "last_used": self.last_used,
            "last_error": self.last_error,
            "last_trace": list(self.last_trace),
            "sources": [
                {"name": "外部 API", "enabled": bool(self.api_base),
                 "target": self.api_base},
                {"name": "Meting 镜像", "enabled": bool(self.meting_api),
                 "target": self.meting_api},
                {"name": "官方外链", "enabled": self.outer_enabled,
                 "target": OUTER_URL_TEMPLATE},
            ],
        }

    # ---------- 回退链 ----------

    async def resolve_audio(
        self, song_id: str, quality: str = "standard"
    ) -> tuple[Optional[SourceResult], list[str]]:
        """按顺序尝试备用音源，返回 (结果, 过程记录)。

        全部失败时返回 (None, 记录)，调用方保留原有错误信息。
        """
        trace: list[str] = []
        self.last_trace = trace
        self.last_used = ""
        self.last_error = ""
        if not self.enabled:
            return None, trace
        if not song_id:
            return None, trace

        for source in self._iter_sources():
            try:
                result = await source.resolve(song_id, quality)
            except Exception as exc:  # noqa: BLE001
                reason = f"{type(exc).__name__}: {exc}"
                trace.append(f"{source.label}: {reason}")
                w(f"[source] {source.label} 失败: {reason}")
                continue
            if not result or not result.url:
                trace.append(f"{source.label}: 未返回可用音频")
                continue
            trace.append(f"{source.label}: 命中")
            self.last_used = source.label
            i(
                f"[source] 回退到 {source.label}: {result.fmt or '?'} "
                f"{result.level or quality} {result.size} bytes"
            )
            return result, trace

        self.last_error = "；".join(trace)
        return None, trace

    async def fetch_lyric(
        self, song_id: str
    ) -> tuple[Optional[str], Optional[str]]:
        """从备用音源取歌词，返回 (原文 LRC, 翻译 LRC)。

        取不到时返回 (None, None)，不影响音频发送。
        """
        if not self.enabled or not song_id:
            return None, None
        for source in self._iter_sources(lyric_only=True):
            try:
                lyric, tlyric = await source.fetch_lyric(song_id)
            except Exception as exc:  # noqa: BLE001
                w(f"[source] {source.label} 歌词获取失败: {type(exc).__name__}: {exc}")
                continue
            if lyric:
                return lyric, tlyric
        return None, None

    def _iter_sources(self, lyric_only: bool = False):
        if self.api_base:
            yield _ApiSource(
                self.api_base,
                self.session,
                self.timeout,
                self.cookie,
                lyric_only=lyric_only,
            )
        if self.meting_api:
            yield _MetingSource(
                self.meting_api, self.session, self.timeout, lyric_only=lyric_only
            )
        if self.outer_enabled and not lyric_only:
            yield _OuterSource(self.session, self.timeout, lyric_only=lyric_only)


# ──────────── 具体音源 ────────────


class _BaseSource:
    label = "base"

    def __init__(self, session, timeout: int, lyric_only: bool = False):
        self.session = session
        self.timeout = timeout
        self.lyric_only = lyric_only

    async def resolve(self, song_id: str, quality: str) -> Optional[SourceResult]:
        raise NotImplementedError

    async def fetch_lyric(self, song_id: str) -> tuple[Optional[str], Optional[str]]:
        return None, None

    # -- HTTP 小工具 --

    def _timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=self.timeout)

    async def _json(self, session, url: str, params: dict, headers: dict | None = None):
        async with session.get(
            url, params=params, headers=headers or {}, timeout=self._timeout()
        ) as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)

    async def _text(self, session, url: str, params: dict, headers: dict | None = None):
        async with session.get(
            url, params=params, headers=headers or {}, timeout=self._timeout()
        ) as resp:
            resp.raise_for_status()
            return await resp.text()


class _ApiSource(_BaseSource):
    """外部 NeteaseCloudMusicApi。

    接口：/song/url/v1（音频直链）、/song/detail（歌曲信息）、/lyric（歌词+翻译）。
    """

    label = "外部 API"

    def __init__(
        self,
        base: str,
        session,
        timeout: int,
        cookie: str,
        lyric_only: bool = False,
    ):
        super().__init__(session, timeout, lyric_only)
        self.base = base.rstrip("/")
        self.cookie = cookie

    def _headers(self) -> dict:
        return {"Cookie": self.cookie} if self.cookie else {}

    async def resolve(self, song_id: str, quality: str) -> Optional[SourceResult]:
        payload = await self._json(
            self._require_session(),
            f"{self.base}/song/url/v1",
            {"id": song_id, "level": quality},
            self._headers(),
        )
        items = payload.get("data") or []
        if not items:
            return None
        item = items[0] or {}
        url = item.get("url") or ""
        if not url:
            return None
        name, artists, album, pic = await self._song_detail(song_id)
        lyric, tlyric = await self.fetch_lyric(song_id)
        return SourceResult(
            url=url,
            fmt=item.get("type") or "",
            size=int(item.get("size") or 0),
            level=item.get("level") or quality,
            name=name,
            artists=artists,
            album=album,
            pic_url=pic,
            lyric=lyric,
            tlyric=tlyric,
            label=self.label,
        )

    async def _song_detail(self, song_id: str):
        try:
            payload = await self._json(
                self._require_session(),
                f"{self.base}/song/detail",
                {"ids": f"[{song_id}]"},
                self._headers(),
            )
        except Exception as exc:  # noqa: BLE001
            d(f"[source] 外部 API 歌曲详情失败: {exc}")
            return "", [], "", ""
        songs = payload.get("songs") or []
        if not songs:
            return "", [], "", ""
        raw = songs[0] or {}
        artists = [
            a.get("name", "")
            for a in (raw.get("ar") or [])
            if a.get("name")
        ]
        album = raw.get("al") or {}
        return (
            raw.get("name", "") or "",
            artists,
            album.get("name", "") or "",
            album.get("picUrl", "") or "",
        )

    async def fetch_lyric(self, song_id: str) -> tuple[Optional[str], Optional[str]]:
        payload = await self._json(
            self._require_session(),
            f"{self.base}/lyric",
            {"id": song_id},
            self._headers(),
        )
        lyric = (payload.get("lrc") or {}).get("lyric") or None
        tlyric = (payload.get("tlyric") or {}).get("lyric") or None
        if lyric and not lyric.strip():
            lyric = None
        if tlyric and not tlyric.strip():
            tlyric = None
        return lyric, tlyric

    def _require_session(self):
        if self.session is None:
            raise RuntimeError("HTTP 会话未就绪")
        return self.session


class _MetingSource(_BaseSource):
    """Meting 镜像：type=url 取直链，type=lyric 取 LRC。"""

    label = "Meting 镜像"

    def __init__(self, api: str, session, timeout: int, lyric_only: bool = False):
        super().__init__(session, timeout, lyric_only)
        self.api = api

    async def resolve(self, song_id: str, quality: str) -> Optional[SourceResult]:
        text = await self._text(
            self._require_session(),
            self.api,
            {"server": "netease", "type": "url", "id": song_id},
        )
        url = (text or "").strip().strip('"')
        if not url.startswith("http"):
            return None
        lyric, tlyric = await self.fetch_lyric(song_id)
        return SourceResult(
            url=url,
            fmt=url.rsplit(".", 1)[-1].split("?")[0].lower() if "." in url else "",
            lyric=lyric,
            tlyric=tlyric,
            label=self.label,
        )

    async def fetch_lyric(self, song_id: str) -> tuple[Optional[str], Optional[str]]:
        text = await self._text(
            self._require_session(),
            self.api,
            {"server": "netease", "type": "lyric", "id": song_id},
        )
        lyric = (text or "").strip() or None
        return lyric, None

    def _require_session(self):
        if self.session is None:
            raise RuntimeError("HTTP 会话未就绪")
        return self.session


class _OuterSource(_BaseSource):
    """网易云官方外链：最后一���兜底，只对非 VIP 歌曲有效。"""

    label = "官方外链"

    async def resolve(self, song_id: str, quality: str) -> Optional[SourceResult]:
        url = OUTER_URL_TEMPLATE.format(song_id=song_id)
        if not await self._probe(url):
            return None
        return SourceResult(url=url, fmt="mp3", label=self.label)

    async def _probe(self, url: str) -> bool:
        session = self.session
        if session is None:
            return False
        try:
            async with session.get(
                url,
                headers={"Range": "bytes=0-1023", "Referer": "https://music.163.com/"},
                timeout=self._timeout(),
            ) as resp:
                resp.raise_for_status()
                ctype = (resp.content_type or "").lower()
                if ctype and not (
                    ctype.startswith("audio/")
                    or ctype in ("application/octet-stream", "video/mp4")
                ):
                    return False
                return bool(await resp.content.read(1024))
        except Exception as exc:  # noqa: BLE001
            d(f"[source] 官方外链探测失败: {exc}")
            return False
