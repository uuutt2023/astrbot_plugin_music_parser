"""视频合成模板基类。

模板负责"封面 + 音频 → mp4"这一步的具体画面；封面下载、内嵌封面提取、
占位图等准备工作由 core/video_synthesizer.py 统一完成，模板只拿到本地封面路径。

新增模板只需继承 VideoTemplate 并在 core/video_templates/__init__.py 注册。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional


def calc_video_size(
    cover_w: int, cover_h: int, max_w: int, max_h: int
) -> tuple[int, int]:
    """按封面原比例缩放到 max_w x max_h 内（不裁切、不放大，宽高取偶数）。"""
    if cover_w <= 0 or cover_h <= 0:
        return max_w, max_h
    scale = min(max_w / cover_w, max_h / cover_h, 1.0)
    new_w = int(cover_w * scale)
    new_h = int(cover_h * scale)
    if new_w % 2 != 0:
        new_w += 1
    if new_h % 2 != 0:
        new_h += 1
    if new_w < 16:
        new_w = 16
    if new_h < 16:
        new_h = 16
    return new_w, new_h


class VideoTemplate:
    """视频合成模板接口。"""

    id: str = ""
    name: str = ""
    description: str = ""
    params: tuple[dict, ...] = ()

    def available(self) -> tuple[bool, str]:
        """返回 (是否可用, 不可用原因)。缺依赖时返回 False，调用方降级到默认模板。"""
        return True, ""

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
        """渲染视频。返回 (是否成功, 信息/失败原因)。"""
        raise NotImplementedError

    def describe(self) -> dict:
        ok, reason = self.available()
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "available": ok,
            "reason": reason,
            "params": [dict(item) for item in self.params],
        }
