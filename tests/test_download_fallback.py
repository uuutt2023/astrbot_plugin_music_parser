"""v0.4.1 回归测试：下载链路加固 + 音质自动降级 + File(URL) 500 修复。

跑：python3 tests/test_download_fallback.py

覆盖实机日志里的三段故障：
  1. [download] 失败: http://m801.music.126.net/...flac -> TimeoutError
  2. [chain.build] mode=video 但合成视频不可用，降级到 audio
  3. RuntimeError: File at path  does not exist → HTTP download failed: 500
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fake_env import install, make_meta  # noqa: E402

install()

from astrbot_plugin_music_parser.core.config_manager import ConfigManager  # noqa: E402
from astrbot_plugin_music_parser.core.downloader import (  # noqa: E402
    DownloadManager,
    url_candidates,
)
from astrbot_plugin_music_parser.core.parser_manager import ParserManager  # noqa: E402
from astrbot_plugin_music_parser.core.parsers import netease as netease_mod  # noqa: E402
from astrbot_plugin_music_parser.core.parsers.base import BaseParser  # noqa: E402
from astrbot_plugin_music_parser.core.parsers.netease import NeteaseParser  # noqa: E402
from astrbot_plugin_music_parser.main import MusicParserPlugin  # noqa: E402
from astrbot_plugin_music_parser.utils import message_builder as mb  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = ""):
    (PASS if cond else FAIL).append(name)
    mark = "OK " if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  -- {detail}" if detail and not cond else ""))


# ──────────── 假 HTTP session ────────────


class _FakeContent:
    def __init__(self, data: bytes):
        self._data = data

    async def read(self, _n: int = -1) -> bytes:
        return self._data

    def iter_chunked(self, size: int):
        async def gen():
            for i in range(0, len(self._data), size):
                yield self._data[i:i + size]

        return gen()


class _FakeResp:
    def __init__(self, status: int = 200, body: bytes = b"", error: Exception | None = None):
        self.status = status
        self._body = body
        self._error = error
        self.content = _FakeContent(body)

    async def __aenter__(self):
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self, _n: int = -1) -> bytes:
        return self._body


class _FakeSession:
    """按 URL 判断成功/失败，并记录所有请求。"""

    def __init__(self, ok_suffix: str = "", fail_all: bool = False):
        self.ok_suffix = ok_suffix
        self.fail_all = fail_all
        self.calls: list[str] = []
        self.closed = False

    def get(self, url, headers=None, cookies=None, timeout=None, **_):
        self.calls.append(url)
        if self.fail_all:
            return _FakeResp(error=TimeoutError())
        if self.ok_suffix and self.ok_suffix in url:
            return _FakeResp(body=b"audio-bytes")
        return _FakeResp(error=TimeoutError())


def _tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="mp_dl_"))


# ──────────── 1. 候选下载地址 ────────────


def test_url_candidates():
    print("\n[1] 候选下载地址：https 优先 + 去重")
    check(
        "http 直链优先换成 https",
        url_candidates("http://m801.music.126.net/a.flac")[0]
        == "https://m801.music.126.net/a.flac",
    )
    check("https 地址不重复请求", url_candidates("https://x/a.flac") == ["https://x/a.flac"])
    check("空地址返回空列表", url_candidates("") == [])


# ──────────── 2. 下载：https 失败退回 http ────────────


def test_download_https_fallback():
    print("\n[2] 下载：https 失败自动退回 http")
    session = _FakeSession(ok_suffix="http://cdn.test/a.mp3")
    dm = DownloadManager(
        cache_dir=_tmpdir(), enabled=True, session=session, retries=0
    )
    res = asyncio.run(dm.download("http://cdn.test/a.mp3", "a.mp3"))
    check("最终下载成功", res.success, str(res.error))
    check(
        "请求顺序为 https → http",
        session.calls == ["https://cdn.test/a.mp3", "http://cdn.test/a.mp3"],
        str(session.calls),
    )
    check("文件内容正确", res.path.exists() and res.path.read_bytes() == b"audio-bytes")
    check("下载计数 +1", dm.stats["downloads"] == 1)


# ──────────── 3. 下载：重试次数 + 超时可配 ────────────


def test_download_retries_and_timeout():
    print("\n[3] 下载：重试次数与超时可配")
    session = _FakeSession(fail_all=True)
    dm = DownloadManager(
        cache_dir=_tmpdir(), enabled=True, session=session, retries=1
    )
    res = asyncio.run(dm.download("http://cdn.test/a.mp3", "b.mp3"))
    check("全部失败时 success=False", not res.success)
    check("1 轮重试 = 4 次请求（2 候选 × 2 轮）", len(session.calls) == 4, str(session.calls))
    check("错误信息带原因", "TimeoutError" in (res.error or ""), str(res.error))
    check("失败计数 +1", dm.stats["failures"] == 1)

    dm2 = DownloadManager(cache_dir=_tmpdir(), enabled=True, session=_FakeSession())
    check("默认超时 120s", dm2.timeout == 120, str(dm2.timeout))
    dm3 = DownloadManager(
        cache_dir=_tmpdir(), enabled=True, session=_FakeSession(), timeout=45
    )
    check("超时可配", dm3.timeout == 45, str(dm3.timeout))


# ──────────── 4. 音质降级链 ────────────


def test_fallback_levels():
    print("\n[4] 音质降级链")
    cfg = ConfigManager({})
    pm = ParserManager(cfg)
    check(
        "网易云 lossless 下面还有 exhigh/standard",
        pm.fallback_levels("netease", "lossless") == ["exhigh", "standard"],
        str(pm.fallback_levels("netease", "lossless")),
    )
    check(
        "网易云 hires 下面依次降",
        pm.fallback_levels("netease", "hires")
        == ["lossless", "exhigh", "standard"],
    )
    check("网易云 standard 已经到底", pm.fallback_levels("netease", "standard") == [])
    check(
        "QQ 音乐 flac 下面降 320/128",
        pm.fallback_levels("tencent", "flac") == ["320", "128"],
        str(pm.fallback_levels("tencent", "flac")),
    )


# ──────────── 5. 重新取直链 ────────────


def test_refetch_audio_url():
    print("\n[5] 重新取直链（换签名 / 降音质）")

    class _DummyParser(BaseParser):
        async def parse(self, identifier):  # noqa: ARG002
            return None

        async def health_check(self):
            return True

    check(
        "基类默认不支持重取",
        asyncio.run(_DummyParser("x", None, "lossless", 10).refetch_audio_url("exhigh"))
        is None,
    )

    original = netease_mod._netease_url_v1
    seen: list[str] = []

    def fake_url_v1(song_id, level, cookies):  # noqa: ARG001
        seen.append(level)
        return {
            "code": 200,
            "data": [
                {
                    "url": f"https://cdn.test/{level}.mp3",
                    "type": "mp3",
                    "size": 1024,
                    "level": level,
                }
            ],
        }

    netease_mod._netease_url_v1 = fake_url_v1
    try:
        parser = NeteaseParser(cookie_str="MUSIC_U=x")
        parser._last_song_id = "2626411039"
        res = asyncio.run(parser.refetch_audio_url("exhigh"))
        check("重取成功", bool(res and res.get("url")), str(res))
        check("按指定音质取", res and res.get("level") == "exhigh", str(res))
        check("请求确实带上了音质", seen == ["exhigh"], str(seen))

        empty = NeteaseParser(cookie_str="")
        empty._last_song_id = "1"
        check("没有 cookie 时返回 None", asyncio.run(empty.refetch_audio_url("exhigh")) is None)
    finally:
        netease_mod._netease_url_v1 = original


# ──────────── 6. 编排：下载失败 → 重取 → 降音质 ────────────


def test_download_audio_fallback_orchestration():
    print("\n[6] 编排：下载失败后重取直链 / 降音质")

    original = netease_mod._netease_url_v1

    def fake_url_v1(song_id, level, cookies):  # noqa: ARG001
        return {
            "code": 200,
            "data": [
                {
                    "url": f"https://cdn.test/{level}.mp3",
                    "type": "mp3",
                    "size": 2048,
                    "level": level,
                }
            ],
        }

    netease_mod._netease_url_v1 = fake_url_v1
    try:
        cfg = ConfigManager({"cookies": {"netease_cookie": "MUSIC_U=x"}})
        session = _FakeSession(ok_suffix="exhigh.mp3")
        dm = DownloadManager(
            cache_dir=_tmpdir(), enabled=True, session=session, retries=0
        )
        pm = ParserManager(cfg)
        pm.get("netease")._last_song_id = "2626411039"

        plugin = MusicParserPlugin.__new__(MusicParserPlugin)
        plugin.config_manager = cfg
        plugin.download_manager = dm
        plugin.parser_manager = pm

        meta = make_meta(
            audio_url="http://m801.music.126.net/a.flac",
            audio_format="flac",
            quality="lossless",
            song_id="2626411039",
        )
        path = asyncio.run(plugin._download_audio(meta))
        check("降级后下载成功", path is not None and Path(path).exists(), str(path))
        check("直链已换成降级后的地址", meta.audio_url.endswith("exhigh.mp3"), meta.audio_url)
        check("格式同步更新", meta.audio_format == "mp3", meta.audio_format)
        check("音质同步更新", meta.quality == "exhigh", meta.quality)
    finally:
        netease_mod._netease_url_v1 = original


# ──────────── 7. File(URL) 500 修复 ────────────


def test_file_url_construction():
    print("\n[7] File 组件：URL 必须走 url= 参数")

    url = "http://m801.music.126.net/a.flac"
    node = mb._try_make_file(url, name_hint="a.flac")
    check("URL 走 url=", getattr(node, "url", "") == url, str(getattr(node, "url", "")))
    check(
        "URL 不再塞进 file=（500 的根因）",
        not getattr(node, "file_", ""),
        str(getattr(node, "file_", "")),
    )

    local = _tmpdir() / "a.mp3"
    local.write_bytes(b"x")
    node2 = mb._try_make_file(str(local), name_hint="a.mp3")
    check("本地路径走 file=", getattr(node2, "file_", "") == str(local))
    check("本地路径不写 url=", not getattr(node2, "url", ""))


# ──────────── 8. video → audio 降级 ────────────


def test_video_degrade_uses_record():
    print("\n[8] video 降级到 audio 时走 Record(URL)")

    meta = make_meta(
        audio_url="https://cdn.test/a.mp3",
        audio_format="mp3",
        audio_size=1024,
    )
    chain = mb.build_song_chain(
        meta,
        show_text=True,
        show_cover=False,
        show_audio=True,
        as_record=False,          # video 模式下的取值
        local_audio_path=None,
        synth_video_path=None,   # 合成视频不可用 → 触发降级
        output_mode="video",
    )
    check("降级后用 Record", any(isinstance(n, mb.Record) for n in chain), str(chain))
    check("降级后不再出现 File", not any(isinstance(n, mb.File) for n in chain), str(chain))


# ──────────── 9. Record(URL) 体积闸门 ────────────


def test_record_url_size_gate():
    print("\n[9] Record(URL) 体积闸门")
    check(
        "小体积 mp3 允许",
        mb._record_url_size_ok(make_meta(audio_format="mp3", audio_size=5 * 1024 * 1024)),
    )
    check(
        "大体积 flac 拒绝（base64 会撑爆单帧）",
        not mb._record_url_size_ok(
            make_meta(audio_format="flac", audio_size=40 * 1024 * 1024)
        ),
    )
    check("体积未知时放行", mb._record_url_size_ok(make_meta(audio_size=0)))

    meta = make_meta(
        audio_url="https://cdn.test/big.flac",
        audio_format="flac",
        audio_size=40 * 1024 * 1024,
    )
    chain = mb.build_song_chain(
        meta,
        show_text=False,
        show_cover=False,
        show_audio=True,
        as_record=True,
        local_audio_path=None,
        synth_video_path=None,
        output_mode="audio",
    )
    files = [n for n in chain if isinstance(n, mb.File)]
    check("超大文件降级到 File(URL)", len(files) == 1, str(chain))
    if files:
        check(
            "File 用的是 url= 而不是 file=",
            getattr(files[0], "url", "") == meta.audio_url
            and not getattr(files[0], "file_", ""),
            str(getattr(files[0], "file_", "")),
        )


# ──────────── 10. 默认配置回归 ────────────


def test_config_defaults():
    print("\n[10] 默认配置回归")
    cfg = ConfigManager({})
    check("默认下载超时 120s", cfg.cache.download_timeout == 120, str(cfg.cache.download_timeout))
    check("默认重试 1 轮", cfg.cache.download_retries == 1, str(cfg.cache.download_retries))
    check("默认开启自动降音质", cfg.quality.auto_fallback is True)
    check("默认音质不变", cfg.quality.netease_level == "lossless")
    check("默认输出模式不变", cfg.message.output_mode == "audio")
    check("默认模板仍是 default", cfg.message.video_template == "default")
    check("回退音源仍默认关闭", cfg.sources.ncm_api_base == "" and cfg.sources.outer_enabled is False)

    cfg2 = ConfigManager(
        {"cache": {"download_timeout": 300, "download_retries": 3},
         "quality": {"auto_fallback": False}}
    )
    check("配置值生效", cfg2.cache.download_timeout == 300 and cfg2.cache.download_retries == 3)
    check("可以关掉自动降级", cfg2.quality.auto_fallback is False)


def main() -> int:
    test_url_candidates()
    test_download_https_fallback()
    test_download_retries_and_timeout()
    test_fallback_levels()
    test_refetch_audio_url()
    test_download_audio_fallback_orchestration()
    test_file_url_construction()
    test_video_degrade_uses_record()
    test_record_url_size_gate()
    test_config_defaults()

    print("\n" + "=" * 52)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    for name in FAIL:
        print(f"  FAIL: {name}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
