"""视频合成模板注册表。

新增模板：继承 VideoTemplate，在本文件 register_template() 注册即可，
core/video_synthesizer.py 会按配置里的 message.video_template 选择。
"""

from __future__ import annotations

from .base import VideoTemplate, calc_video_size
from .default_template import DefaultTemplate
from .vinyl import VinylTemplate

_REGISTRY: dict[str, VideoTemplate] = {}


def register_template(template: VideoTemplate) -> None:
    _REGISTRY[template.id] = template


def get_template(name: str | None) -> VideoTemplate:
    """按名字取模板；未知名字回落到 default（保证不会因为配置写错就发不出视频）。"""
    if name:
        template = _REGISTRY.get(str(name).strip().lower())
        if template is not None:
            return template
    return _REGISTRY["default"]


def list_templates() -> list[dict]:
    """给 WebUI 用的模板清单。"""
    return [template.describe() for template in _REGISTRY.values()]


def template_ids() -> list[str]:
    return list(_REGISTRY)


register_template(DefaultTemplate())
register_template(VinylTemplate())
