"""解析器管理器：按平台分发。

直接 import 内置 vendor 模块，零子进程。
"""

from __future__ import annotations

import asyncio
import traceback
from typing import List, Optional

from .config_manager import ConfigManager
from .constants import PLATFORM_NETEASE
from .link_extractor import ExtractedLink
from .logger import d, e, i, w
from .lyric_tools import plain_lyric
from .parsers.base import SongMetadata
from .parsers.netease import NeteaseParser
from .parsers.tencent import TencentParser


class ParserManager:
    # 音质降级链（从高到低）。下载失败时按这个顺序逐级降。
    #
    # v0.4.1 新增：实机日志里网易云无损直链下载 60s 超时，直接放弃整首歌就没了。
    # 降一档音质，文件小一个数量级（无损 ~40MB → 320k mp3 ~5MB），大概率能下完。
    LEVEL_CHAINS = {
        "netease": ["hires", "lossless", "exhigh", "standard"],
        "tencent": ["master", "atmos_51", "atmos_2", "ape", "flac", "320", "128"],
    }

    def __init__(self, cfg: ConfigManager, source_manager=None):
        self.cfg = cfg
        # 音源回退链（外部 API / Meting 镜像 / 官方外链）；没配置时保持原行为
        self.source_manager = source_manager
        self._parsers = {
            "netease": NeteaseParser(
                cookie_str=cfg.cookies.netease_cookie,
                quality=cfg.quality.netease_level,
            ),
            "tencent": TencentParser(
                cookie_str=cfg.cookies.tencent_cookie,
                quality=cfg.quality.tencent_level,
            ),
        }
        i(
            f"[ParserManager] 初始化: netease(quality={cfg.quality.netease_level}, "
            f"cookie={'YES' if cfg.cookies.netease_cookie else 'NO'}), "
            f"tencent(quality={cfg.quality.tencent_level}, "
            f"cookie={'YES' if cfg.cookies.tencent_cookie else 'NO'})"
        )

    def reload_cookies(self) -> None:
        self._parsers["netease"].set_cookie(self.cfg.cookies.netease_cookie)
        self._parsers["tencent"].set_cookie(self.cfg.cookies.tencent_cookie)
        self._parsers["netease"].quality = self.cfg.quality.netease_level
        self._parsers["tencent"].quality = self.cfg.quality.tencent_level
        i("[ParserManager] 已重载 cookie / quality 配置")

    def get(self, platform: str) -> Optional[object]:
        return self._parsers.get(platform)

    def fallback_levels(self, platform: str, current: str) -> List[str]:
        """当前音质之下还能降到的音质列表（从高到低）。

        current 不在链上时（例如配置了冷门等级），退到链尾最保守的一档。
        """
        chain = self.LEVEL_CHAINS.get(platform) or []
        if not chain:
            return []
        cur = (current or "").strip().lower()
        if cur in chain:
            return chain[chain.index(cur) + 1:]
        return [chain[-1]]

    async def refetch_audio_url(self, platform: str, level: str) -> Optional[dict]:
        """让对应解析器按指定音质重新取一条直链。失败返回 None。"""
        parser = self._parsers.get(platform)
        if parser is None:
            return None
        fn = getattr(parser, "refetch_audio_url", None)
        if fn is None:
            return None
        try:
            return await fn(level)
        except Exception as exc:  # noqa: BLE001
            w(f"[ParserManager] 重新取直链失败 [{platform}/{level}]: {exc}")
            return None

    def enabled(self, platform: str) -> bool:
        is_supported = platform in self._parsers
        is_on = self.cfg.parsers.is_enabled(platform)
        d(f"[ParserManager.enabled] {platform}: supported={is_supported}, on={is_on}")
        return is_supported and is_on

    async def parse(self, link: ExtractedLink) -> SongMetadata:
        i(f"[parse] 开始解析 [{link.platform}] raw={link.raw[:60]!r} id={link.identifier}")
        parser = self._parsers.get(link.platform)
        if parser is None:
            e(f"[parse] 暂不支持的平台: {link.platform}")
            return SongMetadata.from_error(
                source=link.platform, raw=link.raw,
                error=f"暂不支持的平台: {link.platform}",
            )
        try:
            meta = await parser.parse(link.identifier)
            meta.raw = link.raw
        except Exception as exc:  # noqa: BLE001
            e(f"[parse] 异常 [{link.platform}]: {exc}\n{traceback.format_exc()}")
            meta = SongMetadata.from_error(
                source=link.platform, raw=link.raw, error=str(exc)
            )

        if link.platform == PLATFORM_NETEASE and self.source_manager is not None:
            meta = await self._apply_source_fallback(link, meta)

        if meta.error:
            w(f"[parse] 解析失败 [{link.platform}]: {meta.error}")
        else:
            i(
                f"[parse] 解析成功 [{link.platform}]: "
                f"{meta.name} - {'/'.join(meta.artists) if meta.artists else '?'} "
                f"({meta.audio_format} {meta.bitrate})"
                + (f" [来源: {meta.source_detail}]" if meta.source_detail else "")
            )
        return meta

    async def _apply_source_fallback(
        self, link: ExtractedLink, meta: SongMetadata
    ) -> SongMetadata:
        """主音源失败时走回退链；主音源成功但没歌词时借回退链补歌词。

        回退链没配置（默认）时什么都不做，行为与之前完全一致。
        """
        manager = self.source_manager
        if manager is None or not manager.enabled:
            return meta

        if not meta.ok:
            result, trace = await manager.resolve_audio(
                link.identifier, self.cfg.quality.netease_level
            )
            if not result:
                if trace and meta.error:
                    meta.error = f"{meta.error}（回退音源也失败：{'；'.join(trace)}）"
                return meta
            i(f"[parse] 主音源失败，已回退到 {result.label}")
            return SongMetadata(
                source=meta.source,
                name=result.name or meta.name,
                artists=result.artists or meta.artists,
                album=result.album or meta.album,
                pic_url=result.pic_url or meta.pic_url,
                audio_url=result.url,
                audio_format=result.fmt or "mp3",
                audio_size=result.size,
                bitrate=result.level or self.cfg.quality.netease_level,
                quality=result.level or self.cfg.quality.netease_level,
                lyric=result.lyric or meta.lyric,
                tlyric=result.tlyric or meta.tlyric,
                lyric_text=plain_lyric(result.lyric) or meta.lyric_text,
                lyric_translation=plain_lyric(result.tlyric) or meta.lyric_translation,
                song_id=meta.song_id or link.identifier,
                raw=meta.raw,
                source_detail=result.label,
            )

        # 主音源可用但没歌词 → 借回退音源补一次歌词（失败不影响发送）
        if not meta.lyric:
            lyric, tlyric = await manager.fetch_lyric(link.identifier)
            if lyric:
                meta.lyric = lyric
                meta.lyric_text = plain_lyric(lyric)
                d("[parse] 已从回退音源补齐歌词")
            if tlyric and not meta.tlyric:
                meta.tlyric = tlyric
                meta.lyric_translation = plain_lyric(tlyric)
        return meta

    async def parse_many(self, links: List[ExtractedLink]) -> List[SongMetadata]:
        if not links:
            return []
        i(f"[parse_many] 并发解析 {len(links)} 个链接: {[l.platform for l in links]}")
        results = await asyncio.gather(*(self.parse(link) for link in links))
        ok = sum(1 for r in results if r.ok)
        i(f"[parse_many] 完成: {ok}/{len(results)} 成功")
        return results

    async def health_check(self) -> dict:
        d("[ParserManager.health_check] 检查两个后端 cookie 状态")
        out = {}
        for name, parser in self._parsers.items():
            try:
                ok = await parser.health_check()
                out[name] = ok
                d(f"  {name}: {'OK' if ok else 'NO'}")
            except Exception as exc:
                w(f"  {name}: 异常 {exc}")
                out[name] = False
        return out