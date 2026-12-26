"""音频下载与缓存清理。

直链发送对 QQ/微信等平台往往 403，所以默认会先下到本地再发。
网易云 / QQ 音乐音源直链是带签名的临时 URL，必须带 Referer 才能下。
"""

from __future__ import annotations

import asyncio
import re
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import aiohttp

from .logger import d, e, i, w

_SAFE_NAME = re.compile(r"[^A-Za-z0-9一-龥_\-\.\(\)\[\] ]+")


# 下载音频时用的请求头
# - 网易云/QQ 音乐音源直链是带临时签名的，服务器检查 Referer
# - 不带 Referer 会被 403 / 410
_DOWNLOAD_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
}


# 下载相关的默认参数。
#
# v0.4.1 修复（实机日志）：
#   "[download] 失败: http://m801.music.126.net/...flac -> TimeoutError"
# 单首 60s 顶死 + 只试一次 + 只试 http，于是网易云 CDN 一抖动整首歌就没了。
# 现在：超时可配（默认 120s）、https 优先、失败重试。
_DEFAULT_TIMEOUT = 120          # 单次下载总超时（秒）
_DEFAULT_CONNECT_TIMEOUT = 15   # 建连超时（秒）
_DEFAULT_RETRIES = 1            # 失败后额外重试次数（每轮都会换候选 URL）


def url_candidates(url: str) -> list[str]:
    """同一个资源的候选下载地址。

    网易云 / QQ 音乐的 CDN 直链经常是 http://，实测部分环境下 http 连接能建上
    但迟迟不下数据（表现为 TimeoutError）。https 通常更稳，所以**优先试 https**，
    失败再退回原始 http 地址。顺序去重，不会因为已经是 https 而重复请求。
    """
    raw = (url or "").strip()
    if not raw:
        return []
    out: list[str] = []
    if raw.startswith("http://"):
        out.append("https://" + raw[len("http://"):])
    out.append(raw)
    seen: list[str] = []
    for item in out:
        if item not in seen:
            seen.append(item)
    return seen


def safe_filename(name: str, ext: str = "") -> str:
    cleaned = _SAFE_NAME.sub("_", (name or "audio").strip())[:80]
    if not cleaned:
        cleaned = "audio"
    if ext and not cleaned.lower().endswith("." + ext.lower()):
        cleaned = f"{cleaned}.{ext.lstrip('.')}"
    return cleaned


@dataclass
class DownloadResult:
    success: bool
    path: Optional[Path] = None
    error: Optional[str] = None
    size: int = 0


class DownloadManager:
    def __init__(
        self,
        cache_dir: Path,
        enabled: bool = True,
        cleanup_after: int = 600,
        session: Optional[aiohttp.ClientSession] = None,
        cookie_pairs: Optional[dict] = None,
        timeout: int = _DEFAULT_TIMEOUT,
        connect_timeout: int = _DEFAULT_CONNECT_TIMEOUT,
        retries: int = _DEFAULT_RETRIES,
    ):
        self.cache_dir = cache_dir
        self.enabled = enabled
        self.cleanup_after = max(0, int(cleanup_after))
        self._session = session
        # v0.4.1：下载超时 / 重试次数改成可配（原来写死 60s + 只试一次）
        self.timeout = max(10, int(timeout or _DEFAULT_TIMEOUT))
        self.connect_timeout = max(3, int(connect_timeout or _DEFAULT_CONNECT_TIMEOUT))
        self.retries = max(0, int(retries if retries is not None else _DEFAULT_RETRIES))
        # 网易云 VIP 资源下载需要带 Cookie
        self.cookie_pairs = cookie_pairs or {}
        self._cleanup_tasks: set[asyncio.Task] = set()
        # 已登记待清理 / 正在发送的文件：WebUI 清缓存时必须跳过
        self._reserved: set[Path] = set()
        # 命中 / 下载 / 失败计数，给 WebUI 展示
        self.stats = {"downloads": 0, "hits": 0, "failures": 0, "cleared": 0}
        if self.enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            i(
                f"[DownloadManager] 缓存启用: dir={self.cache_dir}, "
                f"cleanup={self.cleanup_after}s, cookies={len(self.cookie_pairs)} 个, "
                f"下载超时={self.timeout}s, 重试={self.retries}"
            )
        else:
            d("[DownloadManager] 缓存未启用")

    def set_session(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        d("[DownloadManager] HTTP session 已绑定")

    def set_cookies(self, cookie_pairs: dict) -> None:
        """热更新 Cookie（用于无损/会员资源下载）。"""
        self.cookie_pairs = dict(cookie_pairs or {})
        d(f"[DownloadManager] Cookie 已更新: {len(self.cookie_pairs)} 个")

    async def download(self, url: str, filename: str) -> DownloadResult:
        if not self.enabled:
            return DownloadResult(success=False, error="缓存未启用")
        if not self._session or self._session.closed:
            return DownloadResult(success=False, error="HTTP 会话未就绪")

        target = self.cache_dir / safe_filename(filename)
        if target.exists() and target.stat().st_size > 0:
            d(f"[download] 命中缓存，跳过下载: {target.name} ({target.stat().st_size}B)")
            self.stats["hits"] += 1
            return DownloadResult(success=True, path=target, size=target.stat().st_size)

        d(f"[download] 开始下载: {url[:80]} -> {target.name}")

        # v0.4.1：候选地址（https 优先）+ 重试。
        # 实机日志里的 TimeoutError 就是"只试一次 + 只试 http + 60s 顶死"三件事叠加。
        candidates = url_candidates(url)
        if not candidates:
            self.stats["failures"] += 1
            return DownloadResult(success=False, error="下载地址为空")

        headers = dict(_DOWNLOAD_HEADERS)
        cookies = self.cookie_pairs or None
        req_timeout = aiohttp.ClientTimeout(
            total=self.timeout, connect=self.connect_timeout, sock_read=self.timeout
        )

        failures: list[str] = []
        rounds = max(1, self.retries + 1)
        for attempt in range(1, rounds + 1):
            for candidate in candidates:
                ok, error = await self._download_once(
                    candidate, target, headers, cookies, req_timeout
                )
                if ok:
                    size = target.stat().st_size
                    i(f"[download] 下载完成: {target.name} ({size} bytes)")
                    self.stats["downloads"] += 1
                    return DownloadResult(success=True, path=target, size=size)
                failures.append(f"{candidate[:70]} -> {error}")
                w(f"[download] 尝试 {attempt}/{rounds} 失败: {error} ({candidate[:70]})")
            if attempt < rounds:
                # 退避 0.5s / 1s / 1.5s…（上限 3s）。重试主要靠换 URL（https→http），
                # 不需要等太久
                await asyncio.sleep(min(0.5 * attempt, 3))

        self.stats["failures"] += 1
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        detail = " | ".join(failures) if failures else "未知错误"
        w(f"[download] 失败（{len(failures)} 次尝试）: {url[:80]}")
        return DownloadResult(success=False, error=detail)

    async def _download_once(
        self,
        url: str,
        target: Path,
        headers: dict,
        cookies: Optional[dict],
        req_timeout,
    ) -> tuple[bool, str]:
        """下载一次。返回 (是否成功, 失败原因)。"""
        try:
            async with self._session.get(
                url, headers=headers, cookies=cookies, timeout=req_timeout
            ) as resp:
                if resp.status >= 400:
                    body_preview = b""
                    try:
                        body_preview = (await resp.read())[:200]
                    except Exception:
                        pass
                    return False, f"HTTP {resp.status} body[:200]={body_preview!r}"
                with target.open("wb") as f:
                    total = 0
                    max_bytes = 200 * 1024 * 1024  # 200MB 上限
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        if chunk:
                            total += len(chunk)
                            if total > max_bytes:
                                w(
                                    f"[download] 超出大小上限 {max_bytes} 字节，终止: {url[:60]}"
                                )
                                f.close()
                                target.unlink(missing_ok=True)
                                return (
                                    False,
                                    f"音频文件超过 {max_bytes // 1024 // 1024}MB 上限",
                                )
                            f.write(chunk)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    def schedule_cleanup(self, path: Path | None) -> None:
        if not self.enabled or not path or not path.exists():
            return
        if self.cleanup_after <= 0:
            return
        d(f"[schedule_cleanup] {path.name} 将于 {self.cleanup_after}s 后清理")
        # 登记为"占用中"：清缓存时跳过，避免发送途中被删
        self._reserved.add(Path(path))
        task = asyncio.create_task(self._delayed_cleanup(path, self.cleanup_after))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    def is_reserved(self, path: Path) -> bool:
        """文件是否正在发送 / 已登记待清理。"""
        return Path(path) in self._reserved

    async def _delayed_cleanup(self, path: Path, delay: int) -> None:
        try:
            await asyncio.sleep(delay)
            if path.exists():
                path.unlink(missing_ok=True)
                d(f"[cleanup] 已清理: {path}")
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            w(f"[cleanup] 失败 {path}: {exc}")
        finally:
            self._reserved.discard(Path(path))

    # ---------- WebUI 缓存统计 / 清理 ----------

    def cache_stats(self) -> dict:
        """缓存目录快照：文件数、总大小、视频/音频数量、最近访问时间等。"""
        files: list[dict] = []
        total_bytes = 0
        video_count = 0
        audio_count = 0
        oldest: float | None = None
        newest: float | None = None
        if self.cache_dir.exists():
            try:
                entries = list(self.cache_dir.iterdir())
            except OSError as exc:
                raise OSError(f"无法读取缓存目录 {self.cache_dir}: {exc}") from exc
            for path in entries:
                if not path.is_file():
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                total_bytes += st.st_size
                if path.suffix.lower() in (".mp4", ".webm", ".mov", ".mkv"):
                    video_count += 1
                else:
                    audio_count += 1
                oldest = st.st_mtime if oldest is None else min(oldest, st.st_mtime)
                newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
                files.append(
                    {
                        "name": path.name,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "reserved": self.is_reserved(path),
                    }
                )
        files.sort(key=lambda item: item["mtime"], reverse=True)
        return {
            "cache_dir": str(self.cache_dir),
            "enabled": self.enabled,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / 1024 / 1024, 2),
            "video_count": video_count,
            "audio_count": audio_count,
            "oldest_mtime": oldest,
            "newest_mtime": newest,
            "cleanup_after": self.cleanup_after,
            "reserved_count": len(self._reserved),
            "stats": dict(self.stats),
            "files": files[:200],
        }

    def clear_cache(
        self, *, expired_only: bool = False, grace_seconds: int = 60
    ) -> dict:
        """清理缓存。

        - 正在发送 / 已登记待清理的文件会被跳过；
        - expired_only=True 时只清理"已经超过 cleanup_after 清理窗口"的文件；
        - 其余情况清理全部，但保留 grace_seconds 内刚写入的文件。
        """
        removed = 0
        skipped = 0
        freed = 0
        errors: list[str] = []
        now = time.time()
        threshold = self.cleanup_after if self.cleanup_after > 0 else 600
        if not self.cache_dir.exists():
            return {
                "removed": 0,
                "skipped": 0,
                "freed_bytes": 0,
                "errors": [],
                "note": "缓存目录不存在",
            }
        try:
            entries = list(self.cache_dir.iterdir())
        except OSError as exc:
            return {
                "removed": 0,
                "skipped": 0,
                "freed_bytes": 0,
                "errors": [str(exc)],
                "note": "无法读取缓存目录",
            }
        for path in entries:
            if not path.is_file():
                continue
            if self.is_reserved(path):
                skipped += 1
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            age = now - st.st_mtime
            if expired_only:
                if age < threshold:
                    skipped += 1
                    continue
            elif age < grace_seconds:
                skipped += 1
                continue
            try:
                size = st.st_size
                path.unlink()
                removed += 1
                freed += size
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
        self.stats["cleared"] += removed
        i(
            f"[cache] 清理完成: 删除 {removed} 个 / 跳过 {skipped} 个 / "
            f"释放 {freed // 1024}KB"
        )
        return {
            "removed": removed,
            "skipped": skipped,
            "freed_bytes": freed,
            "freed_mb": round(freed / 1024 / 1024, 2),
            "errors": errors,
            "note": "",
        }

    async def shutdown(self) -> None:
        for task in list(self._cleanup_tasks):
            if not task.done():
                task.cancel()
        if self._cleanup_tasks:
            await asyncio.gather(*self._cleanup_tasks, return_exceptions=True)
        self._cleanup_tasks.clear()
        d("[DownloadManager] 已关闭")


def default_cache_dir(plugin_data_dir: Path) -> Path:
    return plugin_data_dir / "music_cache"