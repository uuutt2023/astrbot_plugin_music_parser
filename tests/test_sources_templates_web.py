"""v0.4.0 回归测试：音源回退链 + 歌词 + 视频模板 + WebUI 缓存接口。

跑：python3 tests/test_sources_templates_web.py

全部离线：HTTP 用假 session，ffmpeg 合成用本地生成的 1 秒 wav，
不触碰网络与真实账号。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fake_env import install  # noqa: E402

install()

from astrbot_plugin_music_parser.core.config_manager import ConfigManager  # noqa: E402
from astrbot_plugin_music_parser.core.downloader import DownloadManager  # noqa: E402
from astrbot_plugin_music_parser.core.link_extractor import ExtractedLink  # noqa: E402
from astrbot_plugin_music_parser.core.lyric_tools import (  # noqa: E402
    lrc_to_lines,
    plain_lyric,
)
from astrbot_plugin_music_parser.core.parser_manager import ParserManager  # noqa: E402
from astrbot_plugin_music_parser.core.parsers.base import SongMetadata  # noqa: E402
from astrbot_plugin_music_parser.core.source_manager import SourceManager  # noqa: E402
from astrbot_plugin_music_parser.core.video_templates import (  # noqa: E402
    get_template,
    list_templates,
    template_ids,
)
from astrbot_plugin_music_parser.core.video_templates.vinyl import (  # noqa: E402
    VinylTemplate,
)
from astrbot_plugin_music_parser.utils.message_builder import (  # noqa: E402
    build_song_chain,
)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = ""):
    (PASS if cond else FAIL).append(name)
    mark = "\033[32m✓\033[0m" if cond else "\033[31m✗\033[0m"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not cond else ""))


# ──────────── 假 HTTP session ────────────


class _FakeContent:
    def __init__(self, data: bytes):
        self._data = data

    async def read(self, _n: int = -1) -> bytes:
        return self._data


class _FakeResponse:
    def __init__(
        self,
        payload=None,
        text: str = "",
        status: int = 200,
        content_type: str = "application/json",
        content: bytes = b"",
    ):
        self._payload = payload if payload is not None else {}
        self._text = text
        self.status = status
        self.content_type = content_type
        self.content = _FakeContent(content)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return self._text


class _FakeSession:
    """按 URL 片段路由的假 session。"""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params or {}))
        for key, factory in self.routes.items():
            if key in url:
                return factory(params or {})
        return _FakeResponse(status=404)


def _api_routes(url_payload=None, lyric_payload=None, detail_payload=None):
    return {
        "/song/url/v1": lambda p: _FakeResponse(
            payload=url_payload
            if url_payload is not None
            else {"data": [{"url": "https://cdn.test/a.mp3", "type": "mp3",
                            "size": 1024, "level": "standard"}]}
        ),
        "/song/detail": lambda p: _FakeResponse(
            payload=detail_payload
            if detail_payload is not None
            else {"songs": [{"name": "测试歌", "ar": [{"name": "歌手"}],
                            "al": {"name": "专辑", "picUrl": "https://cdn.test/c.jpg"}}]}
        ),
        "/lyric": lambda p: _FakeResponse(
            payload=lyric_payload
            if lyric_payload is not None
            else {"lrc": {"lyric": "[00:01.00]hello"}, "tlyric": {"lyric": "[00:01.00]你好"}}
        ),
    }


# ──────────── 1. 音源回退链 ────────────


def test_source_fallback():
    print("\n[1] 音源回退链：外部 API → Meting 镜像 → 官方外链")

    cfg = ConfigManager({"sources": {"ncm_api_base": "http://api.test"}})
    sm = SourceManager(cfg)
    check("默认未配置回退音源时 enabled=False",
          SourceManager(ConfigManager({})).enabled is False)
    check("配置后 enabled=True", sm.enabled is True)

    sm.set_session(_FakeSession(_api_routes()))
    result, trace = asyncio.run(sm.resolve_audio("123", "standard"))
    check("外部 API 命中", result is not None and result.label == "外部 API",
          str(result))
    check("外部 API 返回直链", bool(result and result.url.startswith("https://")))
    check("外部 API 带歌曲信息", bool(result and result.name == "测试歌"))
    check("外部 API 带歌词", bool(result and result.lyric))
    check("回退过程有记录", bool(trace))

    # 外部 API 失败 → Meting 兜底
    routes = _api_routes()
    routes["/song/url/v1"] = lambda p: _FakeResponse(status=500)
    cfg2 = ConfigManager(
        {"sources": {"ncm_api_base": "http://api.test",
                     "meting_api": "http://meting.test/"}}
    )
    sm2 = SourceManager(cfg2)
    sm2.set_session(
        _FakeSession(
            {
                **routes,
                "meting": lambda p: _FakeResponse(
                    text="https://cdn.test/m.mp3", content_type="text/plain"
                ),
            }
        )
    )
    result2, trace2 = asyncio.run(sm2.resolve_audio("123", "standard"))
    check("外部 API 失败后回退到 Meting",
          result2 is not None and result2.label == "Meting 镜像", str(result2))
    check("回退记录里包含失败原因",
          any("外部 API" in t for t in trace2), str(trace2))

    # 全部失败
    sm3 = SourceManager(ConfigManager({"sources": {"ncm_api_base": "http://api.test"}}))
    sm3.set_session(_FakeSession({}))
    result3, trace3 = asyncio.run(sm3.resolve_audio("123", "standard"))
    check("全部失败时返回 None", result3 is None)
    check("全部失败时有失败记录", bool(trace3))

    # 歌词单独获取
    sm4 = SourceManager(ConfigManager({"sources": {"ncm_api_base": "http://api.test"}}))
    sm4.set_session(_FakeSession(_api_routes()))
    lyric, tlyric = asyncio.run(sm4.fetch_lyric("123"))
    check("能从回退音源取歌词", bool(lyric) and bool(tlyric))


def test_parser_manager_fallback():
    print("\n[2] ParserManager 集成：主音源失败自动回退 / 补歌词")

    class _FailParser:
        name = "netease"

        async def parse(self, identifier):
            return SongMetadata.from_error("netease", identifier, "未配置网易云 Cookie")

        async def health_check(self):
            return False

    class _OkParser:
        name = "netease"

        async def parse(self, identifier):
            return SongMetadata(
                source="netease", name="原曲", artists=["歌手"],
                audio_url="https://cdn.test/main.mp3", audio_format="mp3",
            )

        async def health_check(self):
            return True

    cfg = ConfigManager({"sources": {"ncm_api_base": "http://api.test"}})
    sm = SourceManager(cfg)
    sm.set_session(_FakeSession(_api_routes()))
    pm = ParserManager(cfg, source_manager=sm)
    pm._parsers["netease"] = _FailParser()

    meta = asyncio.run(pm.parse(ExtractedLink("netease", "https://music.163.com/song?id=123", "123")))
    check("主音源失败后回退成功", meta.ok, meta.error or "")
    check("回退结果标记来源", meta.source_detail == "外部 API", meta.source_detail)
    check("回退结果保留直链", meta.audio_url.startswith("https://cdn.test/"))

    # 回退也失败 → 保留原错误并追加说明
    sm_fail = SourceManager(cfg)
    sm_fail.set_session(_FakeSession({}))
    pm2 = ParserManager(cfg, source_manager=sm_fail)
    pm2._parsers["netease"] = _FailParser()
    meta2 = asyncio.run(pm2.parse(ExtractedLink("netease", "x", "123")))
    check("回退也失败时保留原错误", bool(meta2.error) and "回退音源也失败" in meta2.error,
          meta2.error or "")

    # 主音源成功但没歌词 → 从回退音源补
    pm3 = ParserManager(cfg, source_manager=sm)
    pm3._parsers["netease"] = _OkParser()
    meta3 = asyncio.run(pm3.parse(ExtractedLink("netease", "x", "123")))
    check("主音源成功时补齐歌词", bool(meta3.lyric) and bool(meta3.lyric_text),
          f"{meta3.lyric} / {meta3.lyric_text}")
    check("翻译歌词也补齐", bool(meta3.lyric_translation))


# ──────────── 3. 歌词展示 ────────────


def test_lyric_display():
    print("\n[3] 歌词：去时间轴 + 可选翻译")

    lrc = "[00:01.00]第一句\n[00:05.30]第二句\n[00:09.00]第一句"
    check("时间轴被去掉", lrc_to_lines(lrc) == ["第一句", "第二句", "第一句"],
          str(lrc_to_lines(lrc)))
    check("相邻重复行合并", lrc_to_lines("[00:01.00]x\n[00:02.00]x") == ["x"])
    check("纯文本拼接", plain_lyric(lrc) == "第一句\n第二句\n第一句")

    meta = SongMetadata(
        source="netease", name="歌", artists=["人"],
        audio_url="https://x/a.mp3", audio_format="mp3",
        lyric=lrc, lyric_text="第一句\n第二句\n第一句",
        lyric_translation="第一句翻译",
    )
    chain = build_song_chain(meta, show_lyric=True, as_record=False)
    texts = [getattr(n, "text", "") for n in chain]
    check("展示用纯文本歌词", any("第一句" in t and "[00:" not in t for t in texts),
          str(texts))
    check("默认不展示翻译", not any("（翻译）" in t for t in texts), str(texts))

    chain2 = build_song_chain(
        meta, show_lyric=True, show_lyric_translation=True, as_record=False
    )
    texts2 = [getattr(n, "text", "") for n in chain2]
    check("开启后展示翻译", any("（翻译）" in t for t in texts2), str(texts2))


# ──────────── 4. 视频模板 ────────────


def _make_wav(path: Path, seconds: float = 1.0) -> None:
    rate = 8000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(rate * seconds))


def test_templates():
    print("\n[4] 视频模板：注册表 / 未知名字回落 / 渲染")

    ids = template_ids()
    check("注册表含 default", "default" in ids, str(ids))
    check("注册表含 vinyl", "vinyl" in ids, str(ids))
    check("未知模板回落 default", get_template("nope").id == "default")
    check("配置值归一化", ConfigManager({"message": {"video_template": "vinyl"}})
          .message.video_template == "vinyl")
    check("非法模板名回默认",
          ConfigManager({"message": {"video_template": "xxx"}}).message.video_template
          == "default")

    described = {t["id"]: t for t in list_templates()}
    check("模板清单带名称与描述",
          bool(described["vinyl"]["name"]) and bool(described["vinyl"]["description"]))
    check("模板清单带可用状态", "available" in described["vinyl"])

    from astrbot_plugin_music_parser.core.video_synthesizer import (
        find_ffmpeg,
        synthesize_cover_audio_video,
    )

    if not find_ffmpeg():
        print("  （跳过真实合成：未安装 ffmpeg）")
        return

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        audio = td / "a.wav"
        _make_wav(audio)
        for template in ("default", "vinyl"):
            out = td / f"{template}.mp4"
            ok, info = asyncio.run(
                synthesize_cover_audio_video(
                    audio_path=audio, cover_url=None, output_path=out,
                    fps=2, max_width=256, max_height=256,
                    template=template, template_config={"vinyl_speed": 1.0},
                )
            )
            check(f"{template} 模板渲染成功", ok and out.exists(), info)
            if out.exists():
                check(f"{template} 产物是 mp4", b"ftyp" in out.read_bytes()[:64])

    # 模板不可用 → 自动降级到 default
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        audio = td / "a.wav"
        _make_wav(audio)
        out = td / "fallback.mp4"
        vinyl = get_template("vinyl")
        original = vinyl.available
        vinyl.available = lambda: (False, "测试用：假装缺依赖")
        try:
            ok, info = asyncio.run(
                synthesize_cover_audio_video(
                    audio_path=audio, cover_url=None, output_path=out,
                    fps=2, max_width=256, max_height=256, template="vinyl",
                )
            )
        finally:
            vinyl.available = original
        check("模板不可用时降级到 default 并成功", ok and out.exists(), info)


# ──────────── 5. 缓存统计 / 清理 + Web API ────────────


def test_cache_and_web_api():
    print("\n[5] 缓存统计 / 清理 / Web API")

    from astrbot_plugin_music_parser.core import web_api

    with tempfile.TemporaryDirectory() as td:
        cache_dir = Path(td) / "cache"
        dm = DownloadManager(cache_dir=cache_dir, enabled=True, cleanup_after=60)

        old = cache_dir / "old.mp3"
        new = cache_dir / "new.mp3"
        video = cache_dir / "movie.cover.mp4"
        busy = cache_dir / "busy.mp3"
        for path in (old, new, video, busy):
            path.write_bytes(b"x" * 1024)
        old_time = time.time() - 3600
        import os

        os.utime(old, (old_time, old_time))
        dm._reserved.add(busy)

        stats = dm.cache_stats()
        check("统计到 4 个文件", stats["file_count"] == 4, str(stats["file_count"]))
        check("统计到大小", stats["total_bytes"] == 4 * 1024)
        check("区分视频/音频", stats["video_count"] == 1 and stats["audio_count"] == 3,
              f"{stats['video_count']}/{stats['audio_count']}")
        check("统计占用中文件", stats["reserved_count"] == 1)

        cleared = dm.clear_cache(expired_only=True)
        check("过期清理只删旧文件", cleared["removed"] == 1 and not old.exists(),
              str(cleared))
        check("过期清理跳过新文件", new.exists())
        check("过期清理跳过使用中文件", busy.exists())

        cleared2 = dm.clear_cache(expired_only=False, grace_seconds=0)
        check("全量清理解除剩余", cleared2["removed"] == 2, str(cleared2))
        check("全量清理仍跳过使用中文件", busy.exists())
        check("清理后统计更新", dm.cache_stats()["file_count"] == 1)

    # Web API 处理器
    class _FakePlugin:
        def __init__(self):
            self.download_manager = DownloadManager(
                cache_dir=Path(tempfile.mkdtemp()) / "cache", enabled=True
            )
            self.config_manager = ConfigManager({})
            self.source_manager = SourceManager(ConfigManager({}))

        def select_video_template(self, name):
            self.config_manager.set_video_template(name)
            return True, "已保存"

    plugin = _FakePlugin()
    stats_handler = web_api._stats_handler(plugin)
    clear_handler = web_api._clear_handler(plugin)
    templates_handler = web_api._templates_handler(plugin)
    select_handler = web_api._select_handler(plugin)
    sources_handler = web_api._sources_handler(plugin)

    res = asyncio.run(stats_handler())
    check("缓存统计接口返回 ok", res["status"] == "ok", str(res))
    check("缓存统计接口带 file_count", "file_count" in res["data"])

    res = asyncio.run(templates_handler())
    check("模板接口返回清单", res["status"] == "ok"
          and {t["id"] for t in res["data"]["templates"]} >= {"default", "vinyl"})
    check("模板接口带当前模板", res["data"]["current"] == "default")

    res = asyncio.run(select_handler())
    check("未指定模板时返回错误", res["status"] == "error", str(res))

    res = asyncio.run(sources_handler())
    check("音源接口返回状态", res["status"] == "ok" and "sources" in res["data"])

    res = asyncio.run(clear_handler())
    check("清理接口返回 ok", res["status"] == "ok", str(res))


# ──────────── 6. 默认配置回归 ────────────


def test_defaults():
    print("\n[6] 默认配置回归：升级后行为不变")

    cfg = ConfigManager({})
    check("默认视频模板是 default", cfg.message.video_template == "default")
    check("默认黑胶转速 1.0", cfg.message.video_template_vinyl_speed == 1.0)
    check("默认不展示翻译歌词", cfg.message.show_lyric_translation is False)
    check("默认回退音源为空", cfg.sources.ncm_api_base == "")
    check("默认 Meting 为空", cfg.sources.meting_api == "")
    check("默认官方外链关闭", cfg.sources.outer_enabled is False)
    check("默认 output_mode 仍是 audio", cfg.message.output_mode == "audio")

    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
            encoding="utf-8"
        )
    )
    message_items = schema["message"]["items"]
    check("schema 里模板默认值一致", message_items["video_template"]["default"] == "default")
    check("schema 里模板选项含 vinyl",
          "vinyl" in message_items["video_template"]["options"])
    check("schema 里转速默认值一致",
          message_items["video_template_vinyl_speed"]["default"] == 1.0)
    check("schema 里翻译默认关闭",
          message_items["show_lyric_translation"]["default"] is False)
    source_items = schema["sources"]["items"]
    check("schema 回退音源默认关闭",
          source_items["ncm_api_base"]["default"] == ""
          and source_items["outer_enabled"]["default"] is False)
    check("schema 每一层都有 type",
          all("type" in node for node in schema.values())
          and all("type" in node for node in message_items.values()))
    cache_items = schema["cache"]["items"]
    check("schema 里下载超时默认值一致",
          cache_items["download_timeout"]["default"] == 120)
    check("schema 里下载重试默认值一致",
          cache_items["download_retries"]["default"] == 1)
    check("schema 里自动降音质默认开启",
          schema["quality"]["items"]["auto_fallback"]["default"] is True)

    metadata = dict(
        line.split(": ", 1)
        for line in (Path(__file__).resolve().parents[1] / "metadata.yaml")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.startswith(("name: ", "version: ", "repo: "))
    )
    check("metadata 声明了插件页面",
          "views:" in (Path(__file__).resolve().parents[1] / "metadata.yaml")
          .read_text(encoding="utf-8"))
    page = (Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html")
    check("插件页面入口存在", page.is_file())


def main():
    print("=" * 62)
    print("astrbot_plugin_music_parser v0.4.1 音源/歌词/模板/WebUI 回归测试")
    print("=" * 62)
    test_source_fallback()
    test_parser_manager_fallback()
    test_lyric_display()
    test_templates()
    test_cache_and_web_api()
    test_defaults()
    print("\n" + "=" * 62)
    print(f"通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("失败：")
        for name in FAIL:
            print(f"  - {name}")
        sys.exit(1)
    print("全部通过 ✅")


if __name__ == "__main__":
    main()
