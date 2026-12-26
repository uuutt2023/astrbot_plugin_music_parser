"""配置管理：解析 schema、提供按平台开关 / 权限 / 缓存等访问方法。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from .constants import (
    MODE_ALL,
    MODE_AUDIO_ONLY,
    MODE_OFF,
    MODE_TEXT_ONLY,
)


@dataclass
class CookiesConfig:
    netease_cookie: str = ""
    tencent_cookie: str = ""


@dataclass
class ParsersConfig:
    netease: str = MODE_ALL
    tencent: str = MODE_ALL

    def mode(self, platform: str) -> str:
        return getattr(self, platform, MODE_OFF)

    def is_enabled(self, platform: str) -> bool:
        return self.mode(platform) != MODE_OFF

    def has_audio(self, platform: str) -> bool:
        m = self.mode(platform)
        return m in (MODE_ALL, MODE_AUDIO_ONLY)

    def has_text(self, platform: str) -> bool:
        m = self.mode(platform)
        return m in (MODE_ALL, MODE_TEXT_ONLY)


@dataclass
class QualityConfig:
    netease_level: str = "lossless"
    tencent_level: str = "flac"
    # v0.4.1：下载失败时自动降音质重试（关掉就只试一次）
    auto_fallback: bool = True


@dataclass
class TriggerConfig:
    auto_parse: bool = True
    reply_trigger: bool = True
    keywords: List[str] = field(
        default_factory=lambda: ["解析音乐", "音乐解析", "解析", "来一份"]
    )

    def has_keyword(self, text: str) -> bool:
        return any(kw and kw in (text or "") for kw in self.keywords)


@dataclass
class MessageConfig:
    opening_enabled: bool = True
    opening_content: str = "🎵 音乐解析小助手为您服务～"
    show_lyric: bool = False
    send_as_record: bool = True
    show_cover: bool = True

    # v0.3.15 修复：这些字段在 _conf_schema.json 里早就存在，但 ConfigManager
    # 从来没读过，main.py 用 getattr(cfg.message, "output_mode", "audio") 取值
    # 时永远拿到默认值 —— 用户在 WebUI 里选了 video 却被静默忽略。
    output_mode: str = "audio"          # link / audio / video
    video_fps: int = 2
    video_max_width: int = 1920
    video_max_height: int = 1080

    # 视频模板：default（封面静帧，与 v0.3.16 一致）/ vinyl（黑胶唱片机）
    video_template: str = "default"
    video_template_vinyl_speed: float = 1.0
    # 歌词翻译：默认不附带，保持 show_lyric 的原有语义
    show_lyric_translation: bool = False

    # v0.3.15 新增：音频体积治理
    # AstrBot 的 aiocqhttp 适配器会把 Record 组件无条件转成 base64 WAV
    # （ensure_wav → PCM → base64），40MB FLAC 会膨胀成 ~56MB 的单个 JSON 帧，
    # 直接把 WebSocket 打爆。超过 record_max_mb 就先用 ffmpeg 压成 mp3。
    record_max_mb: int = 8              # 超过这个体积就转码
    record_bitrate_kbps: int = 128      # 转码目标码率（上限，实际会按时长自动降）
    record_transcode: bool = True       # 关掉就只做体积判断，不转码
    send_timeout: int = 60              # 单次发送超时（秒）


@dataclass
class PermissionConfig:
    private_enabled: bool = True
    group_enabled: bool = True
    enabled_groups: List[str] = field(default_factory=list)
    admin_id: str = ""

    def check(self, is_private: bool, sender_id: str, group_id: Optional[str]) -> bool:
        if is_private and not self.private_enabled:
            return False
        if not is_private and not self.group_enabled:
            return False
        if not is_private and self.enabled_groups and group_id not in self.enabled_groups:
            return False
        return True


@dataclass
class CacheConfig:
    enable_cache: bool = True
    cache_dir: str = ""
    cleanup_after: int = 600
    # v0.4.1：下载超时 / 重试次数（原来写死 60s + 只试一次）
    download_timeout: int = 120
    download_retries: int = 1


@dataclass
class SourcesConfig:
    """音源回退链配置。

    全部留空/关闭时只用内置 vendor 解析，行为与之前完全一致；
    配置之后，主音源失败会按 外部 API → Meting 镜像 → 官方外链 的顺序回退。
    """

    ncm_api_base: str = ""
    meting_api: str = ""
    outer_enabled: bool = False
    api_timeout: int = 15


@dataclass
class DebugConfig:
    verbose_log: bool = False


class ConfigManager:
    def __init__(self, raw: dict | None):
        raw = raw or {}

        ck = raw.get("cookies") or {}
        self.cookies = CookiesConfig(
            netease_cookie=str(ck.get("netease_cookie", "") or "").strip(),
            tencent_cookie=str(ck.get("tencent_cookie", "") or "").strip(),
        )

        p = raw.get("parsers") or {}
        self.parsers = ParsersConfig(
            netease=p.get("netease", MODE_ALL),
            tencent=p.get("tencent", MODE_ALL),
        )

        q = raw.get("quality") or {}
        self.quality = QualityConfig(
            netease_level=q.get("netease_level", "lossless"),
            tencent_level=q.get("tencent_level", "flac"),
            auto_fallback=bool(q.get("auto_fallback", True)),
        )

        t = raw.get("trigger") or {}
        kw = t.get("keywords") or ["解析音乐", "音乐解析", "解析", "来一份"]
        if isinstance(kw, str):
            kw = [kw]
        self.trigger = TriggerConfig(
            auto_parse=bool(t.get("auto_parse", True)),
            reply_trigger=bool(t.get("reply_trigger", True)),
            keywords=list(kw),
        )

        m = raw.get("message") or {}

        def _mode(raw_value, default: str = "audio") -> str:
            """output_mode 归一化：只认 link/audio/video，别的（含空）回默认。"""
            v = str(raw_value or "").strip().lower()
            return v if v in ("link", "audio", "video") else default

        def _int(raw_value, default: int, *, low: int, high: int) -> int:
            """把配置值安全转成 [low, high] 区间内的整数，非法值回退默认。"""
            try:
                return max(low, min(int(raw_value), high))
            except (TypeError, ValueError):
                return default

        def _float(raw_value, default: float, *, low: float, high: float) -> float:
            """把配置值安全转成 [low, high] 区间内的浮点数，非法值回退默认。"""
            try:
                return max(low, min(float(raw_value), high))
            except (TypeError, ValueError):
                return default

        def _template(raw_value) -> str:
            """视频模板名归一化：只认注册表里的模板名，其余回默认。"""
            from .video_templates import template_ids

            value = str(raw_value or "").strip().lower()
            return value if value in template_ids() else "default"

        self.message = MessageConfig(
            opening_enabled=bool(m.get("opening_enabled", True)),
            opening_content=m.get("opening_content", "🎵 音乐解析小助手为您服务～"),
            show_lyric=bool(m.get("show_lyric", False)),
            send_as_record=bool(m.get("send_as_record", True)),
            show_cover=bool(m.get("show_cover", True)),
            output_mode=_mode(m.get("output_mode")),
            video_fps=_int(m.get("video_fps"), 2, low=1, high=30),
            video_max_width=_int(m.get("video_max_width"), 1920, low=64, high=4096),
            video_max_height=_int(m.get("video_max_height"), 1080, low=64, high=4096),
            video_template=_template(m.get("video_template")),
            video_template_vinyl_speed=_float(
                m.get("video_template_vinyl_speed"), 1.0, low=0.25, high=4.0
            ),
            show_lyric_translation=bool(m.get("show_lyric_translation", False)),
            record_max_mb=_int(m.get("record_max_mb"), 8, low=1, high=100),
            record_bitrate_kbps=_int(m.get("record_bitrate_kbps"), 128, low=32, high=320),
            record_transcode=bool(m.get("record_transcode", True)),
            send_timeout=_int(m.get("send_timeout"), 60, low=5, high=600),
        )

        s = raw.get("sources") or {}
        self.sources = SourcesConfig(
            ncm_api_base=str(s.get("ncm_api_base", "") or "").strip(),
            meting_api=str(s.get("meting_api", "") or "").strip(),
            outer_enabled=bool(s.get("outer_enabled", False)),
            api_timeout=max(3, min(int(s.get("api_timeout", 15) or 15), 120)),
        )

        p = raw.get("permission") or {}
        eg = p.get("enabled_groups") or []
        if isinstance(eg, str):
            eg = [eg]
        self.permission = PermissionConfig(
            private_enabled=bool(p.get("private_enabled", True)),
            group_enabled=bool(p.get("group_enabled", True)),
            enabled_groups=[str(x) for x in eg if str(x).strip()],
            admin_id=str(p.get("admin_id", "") or ""),
        )

        c = raw.get("cache") or {}
        self.cache = CacheConfig(
            enable_cache=bool(c.get("enable_cache", True)),
            cache_dir=str(c.get("cache_dir", "") or ""),
            cleanup_after=int(c.get("cleanup_after", 600)),
            download_timeout=max(10, min(int(c.get("download_timeout", 120) or 120), 600)),
            download_retries=max(0, min(int(c.get("download_retries", 1) or 0), 5)),
        )

        self.debug = DebugConfig(verbose_log=bool((raw.get("debug") or {}).get("verbose_log", False)))

    def set_video_template(self, name: str) -> None:
        """更新内存中的视频模板（WebUI 选择后立即生效，无需重载插件）。"""
        from .video_templates import template_ids

        value = str(name or "").strip().lower()
        self.message.video_template = value if value in template_ids() else "default"