"""ffmpeg 定位与调用的公共小工具（视频合成模板共用）。

放在独立模块里，是为了让 core/video_synthesizer.py 与 core/video_templates/*
都能用它而不产生循环导入；video_synthesizer 仍然对外暴露 find_ffmpeg，
core/audio_fitter.py 依赖这个入口。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Optional

from .logger import d as _log_d, i as _log_i, w as _log_w

_FFMPEG_EXE: Optional[str] = None
_FFMPEG_PROBED = False


def find_ffmpeg() -> Optional[str]:
    """探测可用的 ffmpeg。

    优先级：
    1. imageio-ffmpeg Python 嵌入版（pip 装，无需系统依赖）
    2. 系统 PATH 里的 ffmpeg
    """
    global _FFMPEG_EXE, _FFMPEG_PROBED
    if _FFMPEG_PROBED:
        return _FFMPEG_EXE
    _FFMPEG_PROBED = True

    # 1. imageio-ffmpeg
    try:
        import imageio_ffmpeg  # type: ignore

        _FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()
        if _FFMPEG_EXE and Path(_FFMPEG_EXE).exists():
            _log_i(f"[video_synth] 使用 imageio-ffmpeg: {_FFMPEG_EXE}")
            return _FFMPEG_EXE
    except Exception:
        pass

    # 2. 系统 ffmpeg
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        _FFMPEG_EXE = sys_ffmpeg
        _log_i(f"[video_synth] 使用系统 ffmpeg: {_FFMPEG_EXE}")
        return _FFMPEG_EXE

    _log_w(
        "[video_synth] 未找到 ffmpeg，将无法合成 封面+音频 视频"
        "（可 pip install imageio-ffmpeg 或安装系统 ffmpeg）"
    )
    return None


def probe_tool(ffmpeg: str, name: str) -> Optional[str]:
    """按 ffmpeg 实际路径推导同目录工具，找不到再回退 PATH。

    imageio-ffmpeg 自带的包里没有 ffprobe，写死 "ffprobe" 靠 PATH 查找会白跑一次
    子进程再吃 FileNotFoundError。
    """
    sibling = Path(ffmpeg).with_name(name)
    if sibling.exists():
        return str(sibling)
    return shutil.which(name)


def probe_duration(audio_path: Path, ffmpeg: str | None = None) -> float:
    """探测音频时长（秒）；失败返回 0。"""
    if ffmpeg is None:
        ffmpeg = find_ffmpeg() or ""
    if not ffmpeg:
        return 0.0
    ffprobe = probe_tool(ffmpeg, "ffprobe")
    if not ffprobe:
        return 0.0
    try:
        out = subprocess.check_output(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            stderr=subprocess.STDOUT,
            timeout=10,
        ).decode().strip()
        return float(out)
    except Exception as exc:  # noqa: BLE001
        _log_d(f"[video_synth] 探测音频时长失败: {exc!r}")
        return 0.0
