"""Reliable delivery of captured media to the link owner's Telegram chat.

Everything captured is written to the DB first and then delivered asynchronously.
Failed sends (bot was restarting, Telegram hiccup, Render cold start, ...) are
retried by a background worker with backoff — a capture is never lost.
"""
import asyncio
import html
import json
import time
from pathlib import Path

import config
import db
import runtime

_inflight = set()
MAX_ATTEMPTS = 8
RETRY_DELAYS = [0, 5, 15, 30, 60, 120, 300, 600]


def _guess_os(ua: str) -> str:
    u = (ua or "").lower()
    if "android" in u:
        return "Android"
    if "iphone" in u or "ipad" in u or "cpu os" in u:
        return "iOS"
    if "windows" in u:
        return "Windows"
    if "mac os x" in u or "macintosh" in u:
        return "macOS"
    if "linux" in u:
        return "Linux"
    return "Unknown device"


def _guess_browser(ua: str) -> str:
    u = (ua or "")
    ul = u.lower()
    if "edg/" in ul:
        return "Edge"
    if "opr/" in ul or "opera" in ul:
        return "Opera"
    if "samsungbrowser" in ul:
        return "Samsung Internet"
    if "firefox/" in ul:
        return "Firefox"
    if "chrome/" in ul or "crios" in ul:
        return "Chrome"
    if "safari/" in ul:
        return "Safari"
    return "Browser"


def _fmt_duration(sec) -> str:
    try:
        s = int(round(float(sec)))
    except (TypeError, ValueError):
        return ""
    if s <= 0:
        return ""
    return f"{s // 60}:{s % 60:02d}"


def _fmt_size(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def device_lines(meta: dict) -> list[str]:
    """Human-readable device/network lines for captions and visit notices."""
    ua = (meta or {}).get("ua") or ""
    bits = [_guess_os(ua), _guess_browser(ua)]
    for k in ("screen", "platform"):
        if meta.get(k):
            bits.append(str(meta[k]))
    lines = ["📱 " + html.escape(" · ".join(x for x in bits if x))]

    loc = []
    if meta.get("ip"):
        loc.append(f"🌐 {html.escape(str(meta['ip']))}")
    if meta.get("tz"):
        loc.append(f"🕓 {html.escape(str(meta['tz']))}")
    if meta.get("lang"):
        loc.append(f"🗣 {html.escape(str(meta['lang']))}")
    if loc:
        lines.append(" · ".join(loc))

    extra = []
    if meta.get("battery"):
        extra.append(f"🔋 {html.escape(str(meta['battery']))}")
    if meta.get("network"):
        extra.append(f"📶 {html.escape(str(meta['network']))}")
    if meta.get("cores"):
        extra.append(f"⚙️ {html.escape(str(meta['cores']))} cores")
    if extra:
        lines.append(" · ".join(extra))
    if meta.get("ts_human"):
        lines.append(f"🕒 {html.escape(str(meta['ts_human']))}")
    return lines


def parse_meta(row) -> dict:
    try:
        return json.loads(row.get("meta") or "{}") or {}
    except Exception:
        return {}


def build_caption(cap: dict, link: dict) -> str:
    meta = parse_meta(cap)
    ua = meta.get("ua") or ""
    kind = cap.get("kind") or "media"
    size_txt = _fmt_size(cap.get("size"))
    dur_txt = _fmt_duration(meta.get("duration_sec"))

    if kind == "photo":
        head = "📷 New photo captured"
    else:
        head = "🎥 New video captured"
        if dur_txt:
            head += f" · {dur_txt}"
    if size_txt:
        head += f" · {size_txt}"

    lines = [f"<b>{head}</b>"]

    lbl = (link or {}).get("label")
    code = (link or {}).get("code") or cap.get("link_code") or ""
    if lbl:
        lines.append(f"🔗 <code>{html.escape(code)}</code> — {html.escape(str(lbl))}")
    else:
        lines.append(f"🔗 <code>{html.escape(code)}</code>")

    lines.extend(device_lines(meta))

    return "\n".join(lines)[:1024]


async def send_media(bot, chat_id: int, kind: str, path, caption: str) -> str:
    """Send one capture. Returns how it was sent: photo / video / document."""
    from aiogram.types import FSInputFile

    p = Path(path)
    inp = FSInputFile(str(p), filename=p.name)
    cap = caption[:1024]

    if kind == "photo":
        await bot.send_photo(chat_id=chat_id, photo=inp, caption=cap)
        return "photo"

    # Video: mp4 (H.264) goes out as a playable video; anything else as a file.
    if p.suffix.lower() == ".mp4":
        try:
            await bot.send_video(
                chat_id=chat_id, video=inp, caption=cap, supports_streaming=True
            )
            return "video"
        except Exception:
            inp = FSInputFile(str(p), filename=p.name)

    await bot.send_document(chat_id=chat_id, document=inp, caption=cap)
    return "document"


async def deliver_capture(cid: int, force: bool = False) -> tuple[bool, str]:
    """Try to deliver one capture. Returns (ok, message)."""
    if cid in _inflight:
        return False, "in progress"
    _inflight.add(cid)
    try:
        cap = db.get_capture(cid)
        if not cap:
            return False, "capture not found"
        if cap.get("sent") and not force:
            return True, "already sent"

        bot = runtime.bot
        link = db.get_link(cap["link_code"]) or {}
        owner = cap.get("owner_tg_id") or link.get("owner_tg_id")
        if bot is None:
            return False, "bot not connected"
        if not owner:
            db.capture_result(cid, ok=False, error="link has no owner")
            return False, "no owner"
        p = Path(cap["path"])
        if not p.exists() or p.stat().st_size == 0:
            db.capture_result(cid, ok=False, error="media file missing")
            return False, "file missing"

        caption = build_caption(cap, link)
        try:
            await send_media(bot, int(owner), cap["kind"], p, caption)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"[:300]
            db.capture_result(cid, ok=False, error=msg)
            return False, msg
        db.capture_result(cid, ok=True)
        return True, "sent"
    finally:
        _inflight.discard(cid)


async def run_pending(force: bool = False, limit: int = 10) -> int:
    """Process the unsent queue once. Returns how many were delivered."""
    if runtime.bot is None:
        return 0
    now = int(time.time())
    sent = 0
    tried = 0
    for cap in db.pending_captures():
        if tried >= limit:
            break
        cid = cap["id"]
        if cid in _inflight:
            continue
        att = int(cap.get("attempts") or 0)
        if not force:
            if att >= MAX_ATTEMPTS:
                continue
            wait = RETRY_DELAYS[min(att, len(RETRY_DELAYS) - 1)]
            if att > 0 and now - int(cap.get("last_try") or 0) < wait:
                continue
        tried += 1
        ok, _msg = await deliver_capture(cid, force=True)
        if ok:
            sent += 1
        await asyncio.sleep(0.25)
    return sent


async def delivery_worker(interval: int = 12):
    """Background loop — retries unsent captures forever."""
    while True:
        try:
            if runtime.bot is not None:
                await run_pending()
        except Exception as e:  # never let the worker die
            print(f"[delivery] worker error: {e}")
        await asyncio.sleep(interval)
