"""黑胶唱片机风格模板。

画面：深色渐变背景 + 暗角 + 唱臂 + 缓慢旋转的黑胶唱片（封面作为中心标签）。

实现：Pillow 画出唱片贴图与背景贴图，ffmpeg 的 rotate 滤镜负责旋转与叠加，
      音频转 AAC 256k。与默认模板一致，视频尺寸仍按封面比例缩放。

依赖：Pillow（本插件的可选依赖）。未安装时本模板标记为不可用，
      core/video_synthesizer.py 会自动降级到 default 模板并写日志。

参数：config["vinyl_speed"] —— 转速倍数，1.0 = 12 秒一圈（0.25 ~ 4.0）。
"""

from __future__ import annotations

import asyncio
import math
import subprocess
from pathlib import Path
from typing import Optional

from ..ffmpeg_tools import find_ffmpeg, probe_duration
from ..logger import d as _log_d, i as _log_i, w as _log_w
from .base import VideoTemplate, calc_video_size

# 1.0 转速时一圈的时长（秒）
VINYL_PERIOD_SECONDS = 12.0
# 旋转画布相对唱片贴图的放大倍数（唱片旋转到 45° 时不裁切）
_ROTATE_SCALE = 1.42


def _resample():
    """Pillow 新旧版本的 LANCZOS 常量位置不同。"""
    from PIL import Image

    resampling = getattr(Image, "Resampling", None)
    if resampling is not None:
        return resampling.LANCZOS
    return getattr(Image, "LANCZOS", 1)


class VinylTemplate(VideoTemplate):
    id = "vinyl"
    name = "黑胶唱片机"
    description = (
        "封面作为黑胶唱片中心标签，唱片缓慢旋转；背景带唱臂、渐变与暗角。"
        "需要 Pillow（可选依赖），缺失时自动降级为默认模板。"
    )
    params = (
        {
            "key": "vinyl_speed",
            "label": "转速倍数",
            "type": "number",
            "default": 1.0,
            "min": 0.25,
            "max": 4.0,
        },
    )

    def available(self) -> tuple[bool, str]:
        try:
            import PIL  # noqa: F401
        except Exception:
            return False, "未安装 Pillow，无法渲染黑胶模板"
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
        ok, reason = self.available()
        if not ok:
            return False, reason
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return False, "no ffmpeg"
        config = config or {}
        try:
            speed = float(config.get("vinyl_speed", 1.0) or 1.0)
        except (TypeError, ValueError):
            speed = 1.0
        speed = max(0.25, min(speed, 4.0))
        fps = max(1, min(int(fps), 30))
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
                speed=speed,
            ),
        )

    # ---------- 同步实现（在线程池里跑） ----------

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
        speed: float,
    ) -> tuple[bool, str]:
        from PIL import Image, ImageDraw

        output_path.parent.mkdir(parents=True, exist_ok=True)
        cover_w, cover_h = cover_size
        target_w, target_h = calc_video_size(cover_w, cover_h, max_width, max_height)
        disc_size = max(64, int(min(target_w, target_h) * 0.92) // 2 * 2)

        disc_path = output_path.parent / f".{output_path.name}.vinyl.disc.png"
        bg_path = output_path.parent / f".{output_path.name}.vinyl.bg.png"
        try:
            self._build_disc(Image, ImageDraw, cover_path, disc_path, disc_size)
            self._build_background(Image, ImageDraw, bg_path, target_w, target_h)
        except Exception as exc:  # noqa: BLE001
            _log_w(f"[vinyl] 绘制唱片/背景失败: {exc!r}")
            self._cleanup(disc_path, bg_path)
            return False, f"draw failed: {type(exc).__name__}: {exc}"

        duration_sec = probe_duration(audio_path, ffmpeg)
        omega = 2 * math.pi / VINYL_PERIOD_SECONDS * speed
        filter_complex = (
            f"[1:v]format=rgba,rotate=a={omega:.6f}*t"
            f":ow=iw*{_ROTATE_SCALE}:oh=ih*{_ROTATE_SCALE}:c=none[rot];"
            "[0:v][rot]overlay=(W-w)/2:(H-h)/2:format=auto[v]"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            str(fps),
            "-loop",
            "1",
            "-i",
            str(bg_path),
            "-framerate",
            str(fps),
            "-loop",
            "1",
            "-i",
            str(disc_path),
            "-i",
            str(audio_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "2:a",
            "-r",
            str(fps),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "stillimage",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "256k",
            "-shortest",
        ]
        if duration_sec > 0:
            cmd.extend(["-t", str(duration_sec)])
        cmd.append(str(output_path))
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=180)
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="ignore")[-300:]
                _log_w(f"[vinyl] ffmpeg 合成失败 rc={result.returncode}: {stderr}")
                return False, "ffmpeg failed"
            if not output_path.exists() or output_path.stat().st_size < 1024:
                _log_w(f"[vinyl] ffmpeg 输出文件无效: {output_path}")
                return False, "invalid output"
            return True, "vinyl"
        except subprocess.TimeoutExpired:
            _log_w("[vinyl] ffmpeg 合成超时（180s）")
            return False, "ffmpeg timeout"
        except Exception as exc:  # noqa: BLE001
            _log_w(f"[vinyl] ffmpeg 合成异常: {exc!r}")
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            self._cleanup(disc_path, bg_path)

    @staticmethod
    def _cleanup(*paths: Path) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    # ---------- 画面绘制 ----------

    @staticmethod
    def _build_disc(Image, ImageDraw, cover_path: Path, out_path: Path, size: int) -> None:
        """黑胶唱片：黑色盘面 + 同心纹路 + 封面圆形标签 + 中心轴孔 + 高光弧。"""
        disc = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(disc)
        pad = max(2, int(size * 0.015))
        draw.ellipse([pad, pad, size - pad, size - pad], fill=(18, 18, 20, 255))

        radius = (size - 2 * pad) / 2
        center = size / 2
        grooves = 13
        for i in range(1, grooves):
            rr = radius - radius * i / grooves
            draw.ellipse(
                [center - rr, center - rr, center + rr, center + rr],
                outline=(52, 52, 60, 110),
                width=1,
            )

        label = max(16, int(size * 0.36))
        try:
            cover = Image.open(cover_path).convert("RGB")
        except Exception as exc:  # noqa: BLE001
            _log_d(f"[vinyl] 打开封面失败，用纯色标签: {exc!r}")
            cover = Image.new("RGB", (label, label), (40, 40, 46))
        cover = cover.resize((label, label), _resample())
        mask = Image.new("L", (label, label), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, label - 1, label - 1], fill=255)
        offset = (size - label) // 2
        disc.paste(cover, (offset, offset), mask)

        hole = max(2, int(size * 0.008))
        draw.ellipse(
            [center - hole, center - hole, center + hole, center + hole],
            fill=(0, 0, 0, 255),
        )

        sheen = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        sheen_draw = ImageDraw.Draw(sheen)
        sheen_draw.arc(
            [pad * 3, pad * 3, size - pad * 3, size - pad * 3],
            195,
            320,
            fill=(255, 255, 255, 22),
            width=max(2, int(size * 0.012)),
        )
        disc = Image.alpha_composite(disc, sheen)
        disc.save(out_path, "PNG")

    @staticmethod
    def _build_background(
        Image, ImageDraw, out_path: Path, width: int, height: int
    ) -> None:
        """背景：深色径向渐变 + 暗角 + 唱臂。"""
        bg = VinylTemplate._radial_gradient(
            Image, (width, height), (62, 58, 68), (14, 14, 18)
        )
        # 暗角：中心保留原图、边缘压暗（mask 中心 255、边缘 90）
        vignette = VinylTemplate._radial_gradient(
            Image, (width, height), (255, 255, 255), (90, 90, 90)
        ).convert("L")
        dark = Image.new("RGB", (width, height), (0, 0, 0))
        bg = Image.composite(bg, dark, vignette)

        # 唱臂（静态装饰，不随唱片旋转）
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        pivot = (int(width * 0.86), int(height * 0.14))
        arm_end = (
            int(pivot[0] - min(width, height) * 0.30),
            int(pivot[1] + min(width, height) * 0.26),
        )
        arm_w = max(3, int(min(width, height) * 0.012))
        draw.line([pivot, arm_end], fill=(196, 196, 205, 220), width=arm_w)
        pivot_r = max(6, int(min(width, height) * 0.035))
        draw.ellipse(
            [
                pivot[0] - pivot_r,
                pivot[1] - pivot_r,
                pivot[0] + pivot_r,
                pivot[1] + pivot_r,
            ],
            fill=(120, 120, 130, 235),
        )
        head_r = max(4, int(min(width, height) * 0.022))
        draw.ellipse(
            [
                arm_end[0] - head_r,
                arm_end[1] - head_r,
                arm_end[0] + head_r,
                arm_end[1] + head_r,
            ],
            fill=(226, 226, 234, 235),
        )
        bg = Image.alpha_composite(bg.convert("RGBA"), overlay).convert("RGB")
        bg.save(out_path, "PNG")

    @staticmethod
    def _radial_gradient(Image, size: tuple[int, int], inner, outer):
        """小图生成后放大，得到平滑径向渐变（避免逐像素画大图）。"""
        small = 96
        img = Image.new("RGB", (small, small))
        pixels = img.load()
        center = (small - 1) / 2
        max_r = center
        for y in range(small):
            for x in range(small):
                dx = (x - center) / max_r
                dy = (y - center) / max_r
                t = min(1.0, math.sqrt(dx * dx + dy * dy)) ** 1.6
                pixels[x, y] = tuple(
                    int(inner[c] + (outer[c] - inner[c]) * t) for c in range(3)
                )
        return img.resize(size, Image.BICUBIC)
