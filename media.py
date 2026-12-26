"""Media post-processing: turn browser WebM recordings into Telegram-friendly MP4.

Browsers record with MediaRecorder -> WebM (VP8/VP9 + Opus). Telegram's sendVideo
wants H.264/AAC in an MP4 container, so we transcode with ffmpeg (system ffmpeg or
the static binary bundled by imageio-ffmpeg). If transcoding is impossible the
original WebM is kept and delivered as a document — nothing gets silently dropped.
"""
import asyncio
import shutil
from pathlib import Path

import config


def ffmpeg_bin():
    """System ffmpeg if present, else the bundled static binary from imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


async def _run(cmd, timeout=240):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        return -1, str(e)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, (err or b"")[-400:].decode("utf-8", "ignore")
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        return -1, "timeout"


def _scale_filter() -> str:
    """Downscale to at most 720p (never upscale) — keeps the Render free CPU happy."""
    return "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease"


async def _encode(src: Path, out: Path, crf="28", with_audio=True, timeout=240) -> bool:
    ffmpeg = ffmpeg_bin()
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0",
    ]
    if with_audio:
        cmd += ["-map", "0:a:0?"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-vf", _scale_filter(),
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "64k", "-ac", "1"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(out)]
    rc, _err = await _run(cmd, timeout=timeout)
    return rc == 0 and out.exists() and out.stat().st_size > 800


async def to_mp4(src: Path) -> Path | None:
    """Transcode to MP4 (H.264/AAC). Returns the MP4 path, or None if it failed."""
    if not src.exists() or src.stat().st_size == 0:
        return None
    out = src.with_suffix(".mp4")

    # 1) H.264 + AAC
    if await _encode(src, out, crf="28", with_audio=True):
        return _fit_under_limit(out)

    # 2) H.264 without audio (odd audio track / missing codec)
    out.unlink(missing_ok=True)
    if await _encode(src, out, crf="28", with_audio=False):
        return _fit_under_limit(out)

    # 3) Low-quality fallback (tiny CPU budget / huge recording)
    out.unlink(missing_ok=True)
    if await _encode(src, out, crf="36", with_audio=False, timeout=300):
        return _fit_under_limit(out)

    out.unlink(missing_ok=True)
    return None


def _fit_under_limit(path: Path) -> Path:
    """If the result is still bigger than Telegram allows, keep it (caller may fall
    back to a document) — reported by size only, no destructive re-encode here."""
    return path


def too_big(path: Path) -> bool:
    try:
        return path.stat().st_size > config.TELEGRAM_MAX_BYTES
    except OSError:
        return False
