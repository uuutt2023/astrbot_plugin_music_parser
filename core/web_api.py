"""WebUI Page 的后端接口。

前端 pages/dashboard/index.html 通过 window.AstrBotPluginView.bridge 的
apiGet / apiPost 调用。宿主把前端请求拼成
`/api/v1/plugins/extensions/{插件名}/{endpoint}`，再按插件名之后的路径匹配
这里注册的路由 —— 因此注册路由必须带插件名前缀：

    /astrbot_plugin_music_parser/cache/stats
    /astrbot_plugin_music_parser/cache/clear
    /astrbot_plugin_music_parser/templates
    /astrbot_plugin_music_parser/templates/select
    /astrbot_plugin_music_parser/sources

所有接口都返回统一结构：{"status": "ok"|"error", "message": str, "data": {...}}。
异常一律转成 error 响应，不会把未捕获异常抛给宿主。
"""

from __future__ import annotations

from typing import Any

from .logger import i, w

PLUGIN_NAME = "astrbot_plugin_music_parser"


def _ok(data: Any, message: str = "success") -> dict:
    return {"status": "ok", "message": message, "data": data}


def _err(message: str, data: Any = None) -> dict:
    return {"status": "error", "message": message, "data": data or {}}


async def _read_json_body() -> dict:
    """读取 POST 的 JSON body；老版本宿主没有 astrbot.api.web 时返回空 dict。"""
    try:
        from astrbot.api.web import request  # type: ignore
    except Exception:
        return {}
    try:
        body = await request.json({})
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def register_web_apis(context, plugin) -> None:
    """在插件 context 上注册 WebUI 接口。宿主不支持时只记日志。"""
    if context is None or not hasattr(context, "register_web_api"):
        w("[web_api] 当前宿主不支持 register_web_api，WebUI 页面接口不可用")
        return

    base = f"/{PLUGIN_NAME}"
    context.register_web_api(
        f"{base}/cache/stats", _stats_handler(plugin), ["GET"], "音乐解析缓存统计"
    )
    context.register_web_api(
        f"{base}/cache/clear", _clear_handler(plugin), ["POST"], "清理音乐解析缓存"
    )
    context.register_web_api(
        f"{base}/templates", _templates_handler(plugin), ["GET"], "视频合成模板列表"
    )
    context.register_web_api(
        f"{base}/templates/select",
        _select_handler(plugin),
        ["POST"],
        "选择视频合成模板",
    )
    context.register_web_api(
        f"{base}/sources", _sources_handler(plugin), ["GET"], "音源回退状态"
    )
    i("[web_api] 已注册 WebUI 接口（缓存统计/清理、模板、音源状态）")


def _stats_handler(plugin):
    async def handler(**kwargs) -> dict:
        manager = getattr(plugin, "download_manager", None)
        if manager is None:
            return _err("缓存未启用，无法读取缓存信息")
        try:
            return _ok(manager.cache_stats())
        except OSError as exc:
            return _err(f"读取缓存目录失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"读取缓存信息失败：{type(exc).__name__}: {exc}")

    return handler


def _clear_handler(plugin):
    async def handler(**kwargs) -> dict:
        body = await _read_json_body()
        expired_only = bool(body.get("expired_only", False))
        manager = getattr(plugin, "download_manager", None)
        if manager is None:
            return _err("缓存未启用，无法清理")
        try:
            result = manager.clear_cache(expired_only=expired_only)
        except Exception as exc:  # noqa: BLE001
            return _err(f"清理缓存失败：{type(exc).__name__}: {exc}")
        return _ok(result)

    return handler


def _templates_handler(plugin):
    async def handler(**kwargs) -> dict:
        from .video_templates import list_templates

        cfg = getattr(plugin, "config_manager", None)
        current = getattr(getattr(cfg, "message", None), "video_template", "default")
        return _ok({"current": current, "templates": list_templates()})

    return handler


def _select_handler(plugin):
    async def handler(**kwargs) -> dict:
        from .video_templates import template_ids

        body = await _read_json_body()
        name = str(body.get("template") or "").strip().lower()
        if name not in template_ids():
            return _err(f"未知模板：{name or '(空)'}")
        selector = getattr(plugin, "select_video_template", None)
        if selector is None:
            return _err("当前插件不支持切换模板")
        try:
            ok, reason = selector(name)
        except Exception as exc:  # noqa: BLE001
            return _err(f"切换模板失败：{type(exc).__name__}: {exc}")
        if not ok:
            return _err(reason)
        return _ok({"current": name}, reason or "已保存")

    return handler


def _sources_handler(plugin):
    async def handler(**kwargs) -> dict:
        manager = getattr(plugin, "source_manager", None)
        if manager is None:
            return _ok({"enabled": False, "sources": []})
        try:
            return _ok(manager.describe())
        except Exception as exc:  # noqa: BLE001
            return _err(f"读取音源状态失败：{type(exc).__name__}: {exc}")

    return handler
