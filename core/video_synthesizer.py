"""合成 封面+音频 视频文件。

QQ 视频气泡的画面 = 视频文件的每一帧。如果直接发 FLAC 音频，
QQ 客户端会用默认图标或音频文件的内嵌封面（不一定正确）。

本模块把"封面烧进视频"这件事拆成两层：

- 本模块负责准备工作：找 ffmpeg、准备封面图（URL 下载 → 音频内嵌封面 → 占位图）、
  探测封面尺寸；
- core/video_templates/* 负责具体画面：default（封面静帧，与 v0.3.16 一致）、
  vinyl（黑胶唱片机风格）。

模板渲染失败（缺依赖、ffmpeg 报错等）时自动降级回 default 模板，
再失败才由调用方降级到音频模式。

依赖：ffmpeg（系统 PATH 或者 imageio-ffmpeg Python 嵌入版）；
      vinyl 模板额外需要 Pillow（可选依赖）。
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Optional, Tuple

from .ffmpeg_tools import find_ffmpeg, probe_tool
from .logger import d as _log_d, i as _log_i, w as _log_w
from .video_templates import get_template

__all__ = [
    "find_ffmpeg",
    "synthesize_cover_audio_video",
    "synthesize_to_temp",
    "close_shared_session",
]

# v0.3.16：跨调用复用的 aiohttp session（避免每首歌重做 TCP+TLS 握手）
_SHARED_SESSION: Optional[tuple] = None


def aiohttp_timeout():
    """构造 aiohttp timeout（延迟 import，方便无 aiohttp 环境下降级）。"""
    import aiohttp

    return aiohttp.ClientTimeout(total=15)


async def _get_shared_session():
    """取共享 aiohttp session（懒创建）。

    v0.3.16 性能修复：原来每次下载封面都 `async with aiohttp.ClientSession()`，
    等于每首歌重新做一次 TCP + TLS 握手、用完立刻关掉，连接池完全没用上。
    改成进程内共享一个 session。

    绑定到创建它的 event loop：插件正常运行期间是同一个 loop，但如果测试或
    异常路径换了 loop，aiohttp 会因为 session 绑死在旧 loop 上而报错 ——
    检测到 loop 变了就丢弃重建，比直接抛异常好。
    """
    global _SHARED_SESSION
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _SHARED_SESSION is not None:
        sess, sess_loop = _SHARED_SESSION
        if sess_loop is loop and not sess.closed:
            return sess
        if not sess.closed and sess_loop is not loop:
            try:
                await sess.close()
            except Exception:  # noqa: BLE001
                pass
    try:
        import aiohttp

        _SHARED_SESSION = (aiohttp.ClientSession(), loop)
        return _SHARED_SESSION[0]
    except Exception as exc:  # noqa: BLE001
        _log_w(f"[video_synth] 创建共享 HTTP session 失败: {type(exc).__name__}: {exc}")
        return None


async def close_shared_session() -> None:
    """插件 terminate 时调用，释放共享 session。"""
    global _SHARED_SESSION
    if _SHARED_SESSION is not None:
        sess, _ = _SHARED_SESSION
        if not sess.closed:
            try:
                await sess.close()
            except Exception:  # noqa: BLE001
                pass
        _SHARED_SESSION = None


async def _download_cover(cover_url: str, target: Path) -> bool:
    """下载封面图到本地。失败返回 False。"""
    if not cover_url:
        return False
    session = await _get_shared_session()
    # 拿不到共享 session 就退回一次性 session（正确性优先于性能）
    if session is not None:
        return await _download_cover_with(session, cover_url, target)
    try:
        import aiohttp

        async with aiohttp.ClientSession() as tmp:
            return await _download_cover_with(tmp, cover_url, target)
    except Exception as exc:  # noqa: BLE001
        _log_w(f"[video_synth] 下载封面异常: {type(exc).__name__}: {exc}")
        return False


async def _download_cover_with(session, cover_url: str, target: Path) -> bool:
    try:
        timeout = aiohttp_timeout()
        async with session.get(cover_url, timeout=timeout) as resp:
            if resp.status >= 400:
                _log_w(f"[video_synth] 下载封面失败 HTTP {resp.status}: {cover_url[:60]}")
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as f:
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    if chunk:
                        f.write(chunk)
        return target.exists() and target.stat().st_size > 0
    except Exception as exc:  # noqa: BLE001
        _log_w(f"[video_synth] 下载封面异常: {type(exc).__name__}: {exc}")
        return False


def _extract_embedded_cover(audio_path: Path, target: Path) -> bool:
    """从音频文件内嵌封面提取（FLAC/MP3 通常有）。失败返回 False。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # -an: 不要音频流；-vn: 不要视频流。这里我们要视频流（封面）
        result = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(audio_path),
                "-an",  # 忽略音频
                "-vcodec",
                "copy",
                str(target),
            ],
            capture_output=True,
            timeout=20,
        )
        if result.returncode == 0 and target.exists() and target.stat().st_size > 0:
            return True
        return False
    except Exception as exc:  # noqa: BLE001
        _log_w(f"[video_synth] 提取内嵌封面失败: {type(exc).__name__}: {exc}")
        return False


def _probe_cover_size(cover_path: Path) -> Tuple[int, int]:
    """探测封面图原始尺寸 (w, h)。失败返回 (1920, 1080) 默认值。"""
    try:
        from PIL import Image

        with Image.open(cover_path) as img:
            w, h = img.size
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    try:
        # v0.3.16 修复：原来写死 "ffprobe"，靠 PATH 查找。但 find_ffmpeg() 可能
        # 返回 imageio-ffmpeg 自带的 ffmpeg —— 那个包里**没有 ffprobe**，
        # 于是每次都白 spawn 一次进程再吃 FileNotFoundError，静默退回 1920x1080。
        # 现在从 ffmpeg 的实际路径推导 ffprobe，与 audio_fitter.probe_duration 保持一致。
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg 不可用")
        ffprobe = probe_tool(ffmpeg, "ffprobe")
        if not ffprobe:
            raise FileNotFoundError(f"ffprobe 不存在: {ffprobe}")
        probe_cmd = [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=s=x:p=0",
            str(cover_path),
        ]
        out = subprocess.check_output(
            probe_cmd, stderr=subprocess.STDOUT, timeout=10
        ).decode().strip()
        w, h = out.split("x")
        return int(w), int(h)
    except Exception as exc:  # noqa: BLE001
        _log_d(f"[video_synth] 探测封面尺寸失败，用默认值 1920x1080: {type(exc).__name__}")
        return 1920, 1080


def _write_placeholder_cover(target: Path) -> bool:
    """没有封面时生成一张纯色占位图（ffmpeg 可以接受，但视频气泡会黑屏）。"""
    try:
        from PIL import Image

        img = Image.new("RGB", (1920, 1080), color=(30, 30, 30))
        img.save(target, "JPEG", quality=85)
        return True
    except Exception:
        return False


async def synthesize_cover_audio_video(
    *,
    audio_path: Path,
    cover_url: Optional[str],
    output_path: Path,
    fps: int = 2,
    max_width: int = 1920,
    max_height: int = 1080,
    template: str = "default",
    template_config: Optional[dict] = None,
) -> Tuple[bool, str]:
    """合成 封面+音频 的 mp4 视频。返回 (成功, 备注/失败原因)。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False, "no ffmpeg"

    audio_path = Path(audio_path)
    output_path = Path(output_path)
    if not audio_path.exists():
        return False, f"audio not found: {audio_path}"

    # 所有阻塞调用（ffmpeg / ffprobe 子进程）都通过这个 loop 丢进线程池
    loop = asyncio.get_running_loop()

    # 1) 准备封面图
    cover_path = output_path.parent / f".{output_path.name}.cover.jpg"
    cover_ok = False
    cover_source = ""

    # 1a) 优先下载 URL 封面
    if cover_url:
        if await _download_cover(cover_url, cover_path):
            cover_ok = True
            cover_source = "url"

    # 1b) 退回：从音频文件内嵌封面提取
    #     v0.3.16 性能修复：这里是 subprocess.run(timeout=20)，**同步**调用会直接
    #     卡住 event loop。async bot 被卡住意味着这段时间内它对所有消息都无响应，
    #     不只是当前这首。丢进 executor 执行。
    if not cover_ok:
        extracted = await loop.run_in_executor(
            None, _extract_embedded_cover, audio_path, cover_path
        )
        if extracted:
            cover_ok = True
            cover_source = "embedded"

    if not cover_ok:
        # 兜底：生成一张纯色占位图（ffmpeg 可以接受，但视频气泡会黑屏）
        if _write_placeholder_cover(cover_path):
            cover_ok = True
            cover_source = "placeholder"

    if not cover_ok:
        return False, "no cover image available"

    _log_i(
        f"[video_synth] 准备合成: audio={audio_path.name} "
        f"cover={cover_path.name} ({cover_source}) -> {output_path.name}"
    )

    cover_size = await loop.run_in_executor(None, _probe_cover_size, cover_path)

    # 2) 渲染（模板层）
    renderer = get_template(template)
    ok, reason = True, ""
    available, why = renderer.available()
    if not available:
        _log_w(
            f"[video_synth] 模板 {renderer.id} 不可用（{why}），改用 default 模板"
        )
        renderer = get_template("default")

    ok, reason = await renderer.render(
        audio_path=audio_path,
        cover_path=cover_path,
        output_path=output_path,
        fps=fps,
        max_width=max_width,
        max_height=max_height,
        cover_size=cover_size,
        config=template_config or {},
    )

    # 3) 模板失败 → 降级到 default 再试一次
    if not ok and renderer.id != "default":
        _log_w(
            f"[video_synth] 模板 {renderer.id} 渲染失败（{reason}），"
            f"降级到 default 模板重试"
        )
        default_renderer = get_template("default")
        ok, reason = await default_renderer.render(
            audio_path=audio_path,
            cover_path=cover_path,
            output_path=output_path,
            fps=fps,
            max_width=max_width,
            max_height=max_height,
            cover_size=cover_size,
            config=template_config or {},
        )

    # 清理临时封面
    try:
        cover_path.unlink(missing_ok=True)
    except Exception:
        pass

    if ok:
        size = output_path.stat().st_size
        _log_i(
            f"[video_synth] 合成成功: {output_path.name} "
            f"({size // 1024 // 1024}MB, cover={cover_source}, "
            f"template={renderer.id})"
        )
        return True, renderer.id

    # 失败清理
    try:
        output_path.unlink(missing_ok=True)
    except Exception:
        pass
    return False, reason or "ffmpeg failed"


async def synthesize_to_temp(
    *,
    audio_path: Path,
    cover_url: Optional[str],
    fps: int = 2,
    max_width: int = 1920,
    max_height: int = 1080,
    template: str = "default",
    template_config: Optional[dict] = None,
) -> Optional[Path]:
    """合成视频到 audio 同目录的临时文件，返回合成后的路径。失败返回 None。"""
    output_path = audio_path.with_suffix(".cover.mp4")
    if output_path.exists():
        # 缓存命中（同一首歌），直接复用
        try:
            # 检查时效：mtime 比 audio 新就行
            if output_path.stat().st_mtime >= audio_path.stat().st_mtime:
                _log_i(f"[video_synth] 命中缓存: {output_path.name}")
                return output_path
        except OSError:
            pass
    ok, info = await synthesize_cover_audio_video(
        audio_path=audio_path,
        cover_url=cover_url,
        output_path=output_path,
        fps=fps,
        max_width=max_width,
        max_height=max_height,
        template=template,
        template_config=template_config,
    )
    return output_path if ok else None
