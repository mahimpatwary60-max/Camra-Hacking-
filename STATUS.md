# CamPhantom — STATUS

- Version: 3.0 (2026-12-26)
- Stack: Python 3.11+, aiogram 3, FastAPI/uvicorn, SQLite, vanilla JS admin SPA

## v3.0 changes — fixes
- **Video not arriving in chat**: browser WebM is now transcoded to H.264/AAC MP4 with
  ffmpeg (`media.py`: libx264 + aac + faststart, 720p cap; fallbacks: no-audio, low quality,
  then original WebM sent as document). v2's `-c copy` produced VP8-in-MP4 that Telegram's
  sendVideo rejected, and failed sends were never retried.
- **Capture not working**:
  - camera no longer dies when audio permission/device is missing (4-step getUserMedia fallback);
  - snapshot waits for real video frames (`videoWidth > 0`) instead of a fixed 800 ms timer;
  - WebSocket auto-reconnects (exponential backoff, 12 attempts) and **resumes the same
    recording** — session id, 12 s server grace window, buffered chunks flushed on reconnect;
  - explicit `finish` message + flush delay so the last recorder chunk is never lost;
  - client waits for server `ready` before starting the countdown;
  - Render free sleep/cold start handled by reconnect + self keep-alive ping.

## v3.0 changes — new / premium
- Reliable delivery queue (`delivery.py`): captures written to DB first, background worker
  retries unsent ones with backoff (8 attempts), `/healthz` unaffected.
- Bot link wizard: mode (full / photo / video / burst), length, delay, camera, one-time
  (Premium). Link cards with enable/disable/delete/stats. Premium limits
  (`free_max_seconds` 30s, premium up to 300s, custom delay, one-time links).
- Capture page: photo burst, front/back camera, device fingerprint (OS/browser/screen/tz/
  lang/battery/network/cores), progress bar, connection indicator.
- Owner gets "👁 Link opened — camera allowed" ping (`notify_visits` setting).
- In-bot admin panel: 📥 Captures list/card (resend, send copy, delete), 🔁 Retry unsent,
  new settings (default_seconds, free_max_seconds, burst_photos, notify_visits).
- Web admin: capture status badges, device info, resend/delete/retry, link mode/seconds.

## Verified (2026-12-26, local e2e)
- Headless Chromium with fake camera: `/c/<code>` (full, 8 s) → 2 JPEG snaps + 7.99 s
  H.264/AAC 1280x720 MP4 captured, delivered via fake bot, DB `sent=1`.
- Burst mode → 5 photos captured. One-time link → 2nd open returns 404, link disabled.
- WebSocket drop/reconnect with same sid → single 1500-byte capture (1000 + 500 appended).
- Delivery failure → attempts=1 recorded; `run_pending(force=True)` delivered on retry.
- Admin API: login, stats, links create (mode/seconds), captures list, resend, retry, visits.
- py_compile all modules.

## Notes
- Render free plan sleeps after 15 min idle — `KEEPALIVE=1` (default) self-pings `/healthz`
  every 10 min; add an external pinger for belt-and-braces.
- Free plan has no disk: DB resets on redeploy (delivered media stays in Telegram).
- 60 s of 720p takes roughly 20–90 s to transcode on Render's free CPU — the upload happens
  right after the recording ends.
