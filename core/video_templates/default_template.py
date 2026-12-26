"""默认模板：封面静帧循环 + 音频 → mp4。

与 v0.3.16 的行为**完全一致**（同样的 ffmpeg 参数、同样的尺寸策略），
只是把原来的 _run_ffmpeg_synth 搬进模板体系，方便新增其它视觉模板。
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Optional

from ..ffmpeg_tools import find_ffmpeg, probe_duration
from ..logger import d as _log_d, i as _log_i, w as _log_w
from .base import VideoTemplate, calc_video_size


class DefaultTemplate(VideoTemplate):
    id = "default"
    name = "默认（封面静帧）"
    description = "封面作为静态画面循环，音频转 AAC 256k。v0.3.16 的原始行为。"

    async def render(
        self,
        *,
        audio_path: Path,
        cover_path: Path,
        output_path: Path,
        fps: int,
        max_width: int,
        max_height: int,
        cover_size: tuple[int, int],
        config: Optional[dict] = None,
    ) -> tuple[bool, str]:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return False, "no ffmpeg"
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: self._render_sync(
                ffmpeg=ffmpeg,
                audio_path=audio_path,
                cover_path=cover_path,
                output_path=output_path,
                fps=fps,
                max_width=max_width,
                max_height=max_height,
                cover_size=cover_size,
            ),
        )

    def _render_sync(
        self,
        *,
        ffmpeg: str,
        audio_path: Path,
        cover_path: Path,
        output_path: Path,
        fps: int,
        max_width: int,
        max_height: int,
        cover_size: tuple[int, int],
    ) -> tuple[bool, str]:
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            duration_sec = probe_duration(audio_path, ffmpeg)
            cover_w, cover_h = cover_size
            target_w, target_h = calc_video_size(
                cover_w, cover_h, max_width, max_height
            )
            fps = max(1, min(int(fps), 30))
            _log_i(
                f"[video_synth] 封面原尺寸 {cover_w}x{cover_h} -> "
                f"视频尺寸 {target_w}x{target_h} (max {max_width}x{max_height}, fps={fps})"
            )
            cmd = [
                ffmpeg,
                "-y",
                "-r",
                str(fps),
                "-loop",
                "1",
                "-i",
                str(cover_path),
                "-i",
                str(audio_path),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-tune",
                "stillimage",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black",
            ]
            if duration_sec > 0:
                cmd.extend(["-t", str(duration_sec)])
            cmd.append(str(output_path))
            result = subprocess.run(cmd, capture_output=True, timeout=120)
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="ignore")[-300:]
                _log_w(f"[video_synth] ffmpeg 合成失败 rc={result.returncode}: {stderr}")
                return False, "ffmpeg failed"
            if not output_path.exists() or output_path.stat().st_size < 1024:
                _log_w(f"[video_synth] ffmpeg 输出文件无效: {output_path}")
                return False, "invalid output"
            return True, "default"
        except subprocess.TimeoutExpired:
            _log_w("[video_synth] ffmpeg 合成超时（120s）")
            return False, "ffmpeg timeout"
        except Exception as exc:  # noqa: BLE001
            _log_w(f"[video_synth] ffmpeg 合成异常: {exc!r}")
            return False, f"{type(exc).__name__}: {exc}"
