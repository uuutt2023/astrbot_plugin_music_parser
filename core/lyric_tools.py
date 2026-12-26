"""歌词文本处理：LRC → 纯文本 / 翻译合并。

music_parser 内置 vendor 解析返回的是带时间轴的原始 LRC（lyric）+ 翻译（tlyric）；
tzyc_music 走 NeteaseCloudMusicApi 的 /lyric 接口拿到的也是同样的 lrc/tlyric，
展示前把时间轴标签去掉。这里提供统一的纯文本化工具，两条获取途径共用，
避免"解析得到歌词但聊天窗口里是一堆 [00:12.34] 时间轴"的情况。
"""

from __future__ import annotations

import re

# [00:12.34] / [00:12] 形式的时间轴标签，以及 [ti:...] / [ar:...] 元信息标签
_LRC_TAG = re.compile(r"\[[^\]]*\]")


def strip_lrc_tags(text: str | None) -> str:
    """去掉所有 [xxx] 标签，返回剩余文本（保留换行）。"""
    if not text:
        return ""
    return _LRC_TAG.sub("", text)


def lrc_to_lines(text: str | None) -> list[str]:
    """LRC → 纯文本行列表。

    - 去掉时间轴 / 元信息标签
    - 丢掉空行
    - 合并相邻重复行（LRC 里同一句常对应多个时间点）
    """
    if not text:
        return []
    lines: list[str] = []
    for raw in text.splitlines():
        line = _LRC_TAG.sub("", raw).strip()
        if not line:
            continue
        if lines and lines[-1] == line:
            continue
        lines.append(line)
    return lines


def plain_lyric(text: str | None) -> str:
    """纯文本歌词（去掉时间轴），多行用 `\n` 连接。"""
    return "\n".join(lrc_to_lines(text))


def lyric_display_text(
    lyric: str | None, translation: str | None = None
) -> str:
    """展示用歌词文本：原文纯文本行（+ 可选翻译块）。"""
    lines = lrc_to_lines(lyric)
    if translation:
        trans = lrc_to_lines(translation)
        if trans:
            lines = lines + ["", "（翻译）", *trans]
    return "\n".join(lines)
