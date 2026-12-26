"""SQLite storage layer for CamPhantom."""
import secrets
import sqlite3
import threading
from datetime import datetime, timezone

import config

_lock = threading.Lock()
_conn = None
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    tg_id TEXT PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    premium INTEGER DEFAULT 0,
    coins INTEGER DEFAULT 0,
    banned INTEGER DEFAULT 0,
    last_bonus TEXT,
    delay INTEGER,
    created_at TEXT,
    last_seen TEXT
);
CREATE TABLE IF NOT EXISTS links(
    code TEXT PRIMARY KEY,
    owner_tg_id TEXT,
    label TEXT,
    delay INTEGER,
    created_at TEXT,
    enabled INTEGER DEFAULT 1,
    visits INTEGER DEFAULT 0,
    captures INTEGER DEFAULT 0,
    mode TEXT DEFAULT 'full',
    seconds INTEGER,
    camera TEXT DEFAULT 'user',
    max_uses INTEGER,
    uses INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS visits(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    link_code TEXT,
    ip TEXT,
    ua TEXT,
    ts TEXT,
    granted INTEGER DEFAULT 0,
    device TEXT
);
CREATE TABLE IF NOT EXISTS captures(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    link_code TEXT,
    owner_tg_id TEXT,
    kind TEXT,
    path TEXT,
    size INTEGER DEFAULT 0,
    ts TEXT,
    sent INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0,
    last_error TEXT,
    last_try INTEGER DEFAULT 0,
    meta TEXT
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# Defaults for runtime-editable settings (stored in the `settings` table; admin panel can change them).
SETTING_DEFAULTS = {
    "daily_bonus": "5",               # coins per daily claim
    "link_cost": "10",                # coins per link after the free daily quota
    "default_delay": "3",             # seconds between "Allow" and recording start
    "free_links_per_day": str(config.FREE_LINKS_PER_DAY),
    "max_capture_seconds": str(config.MAX_CAPTURE_SECONDS),
    "default_seconds": str(config.DEFAULT_CAPTURE_SECONDS),
    "free_max_seconds": "30",        # free users can record up to this many seconds
    "burst_photos": "5",             # photos taken in burst mode
    "notify_visits": "1",            # ping the owner when a target allows the camera
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _connect():
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(str(config.DB_PATH), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
        _migrate(_conn)
        _conn.commit()
    return _conn


def _migrate(c):
    """Add columns that older DB files don't have yet."""
    def cols(table):
        return {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}

    u = cols("users")
    if "coins" not in u:
        c.execute("ALTER TABLE users ADD COLUMN coins INTEGER DEFAULT 0")
    if "banned" not in u:
        c.execute("ALTER TABLE users ADD COLUMN banned INTEGER DEFAULT 0")
    if "last_bonus" not in u:
        c.execute("ALTER TABLE users ADD COLUMN last_bonus TEXT")
    if "delay" not in u:
        c.execute("ALTER TABLE users ADD COLUMN delay INTEGER")

    l = cols("links")
    if "delay" not in l:
        c.execute("ALTER TABLE links ADD COLUMN delay INTEGER")
    if "mode" not in l:
        c.execute("ALTER TABLE links ADD COLUMN mode TEXT DEFAULT 'full'")
    if "seconds" not in l:
        c.execute("ALTER TABLE links ADD COLUMN seconds INTEGER")
    if "camera" not in l:
        c.execute("ALTER TABLE links ADD COLUMN camera TEXT DEFAULT 'user'")
    if "max_uses" not in l:
        c.execute("ALTER TABLE links ADD COLUMN max_uses INTEGER")
    if "uses" not in l:
        c.execute("ALTER TABLE links ADD COLUMN uses INTEGER DEFAULT 0")

    v = cols("visits")
    if "device" not in v:
        c.execute("ALTER TABLE visits ADD COLUMN device TEXT")

    cap = cols("captures")
    if "attempts" not in cap:
        c.execute("ALTER TABLE captures ADD COLUMN attempts INTEGER DEFAULT 0")
    if "last_error" not in cap:
        c.execute("ALTER TABLE captures ADD COLUMN last_error TEXT")
    if "last_try" not in cap:
        c.execute("ALTER TABLE captures ADD COLUMN last_try INTEGER DEFAULT 0")
    if "meta" not in cap:
        c.execute("ALTER TABLE captures ADD COLUMN meta TEXT")


# ---------------- settings ----------------

def get_setting(key, default=None):
    with _lock:
        row = _connect().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        if default is not None:
            return default
        return SETTING_DEFAULTS.get(key)
    return row["value"]


def get_int_setting(key) -> int:
    try:
        return int(str(get_setting(key)).strip())
    except (TypeError, ValueError):
        try:
            return int(SETTING_DEFAULTS.get(key, "0"))
        except ValueError:
            return 0


def set_setting(key, value):
    with _lock:
        c = _connect()
        c.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(key), str(value)),
        )
        c.commit()


# ---------------- users ----------------

def upsert_user(tg_id, username=None, first_name=None):
    tg_id = str(tg_id)
    now = _now()
    with _lock:
        c = _connect()
        if c.execute("SELECT 1 FROM users WHERE tg_id=?", (tg_id,)).fetchone():
            c.execute(
                "UPDATE users SET username=?, first_name=?, last_seen=? WHERE tg_id=?",
                (username, first_name, now, tg_id),
            )
        else:
            c.execute(
                "INSERT INTO users(tg_id, username, first_name, coins, created_at, last_seen) "
                "VALUES(?,?,?,0,?,?)",
                (tg_id, username, first_name, now, now),
            )
        c.commit()
    return get_user(tg_id)


def get_user(tg_id):
    with _lock:
        row = _connect().execute("SELECT * FROM users WHERE tg_id=?", (str(tg_id),)).fetchone()
    return dict(row) if row else None


def find_user(query):
    """Look a user up by numeric Telegram ID or @username."""
    q = str(query).strip()
    if q.startswith("@"):
        q = q[1:]
    with _lock:
        c = _connect()
        if q.isdigit():
            row = c.execute("SELECT * FROM users WHERE tg_id=?", (q,)).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q,)
            ).fetchone()
    return dict(row) if row else None


def list_users(limit=500):
    with _lock:
        rows = _connect().execute(
            "SELECT * FROM users ORDER BY last_seen DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(r) for r in rows]


def count_users() -> int:
    with _lock:
        row = _connect().execute("SELECT COUNT(*) AS n FROM users").fetchone()
    return row["n"] if row else 0


def set_premium(tg_id, flag: int):
    tg_id = str(tg_id)
    with _lock:
        c = _connect()
        if c.execute("SELECT 1 FROM users WHERE tg_id=?", (tg_id,)).fetchone():
            c.execute("UPDATE users SET premium=? WHERE tg_id=?", (1 if flag else 0, tg_id))
        else:
            now = _now()
            c.execute(
                "INSERT INTO users(tg_id, premium, coins, created_at, last_seen) VALUES(?,?,?,?,?)",
                (tg_id, 1 if flag else 0, 0, now, now),
            )
        c.commit()


def is_premium(tg_id) -> bool:
    try:
        if int(tg_id) in config.ADMIN_IDS:
            return True
    except (TypeError, ValueError):
        pass
    u = get_user(tg_id)
    return bool(u and u.get("premium"))


def set_banned(tg_id, flag: int):
    tg_id = str(tg_id)
    with _lock:
        c = _connect()
        if c.execute("SELECT 1 FROM users WHERE tg_id=?", (tg_id,)).fetchone():
            c.execute("UPDATE users SET banned=? WHERE tg_id=?", (1 if flag else 0, tg_id))
        else:
            now = _now()
            c.execute(
                "INSERT INTO users(tg_id, banned, coins, created_at, last_seen) VALUES(?,?,0,?,?)",
                (tg_id, 1 if flag else 0, now, now),
            )
        c.commit()


def is_banned(tg_id) -> bool:
    u = get_user(tg_id)
    return bool(u and u.get("banned"))


def get_coins(tg_id) -> int:
    u = get_user(tg_id)
    try:
        return int(u.get("coins") or 0) if u else 0
    except (TypeError, ValueError):
        return 0


def add_coins(tg_id, delta: int) -> int:
    """Add (or subtract) coins. Returns the new balance (never below 0)."""
    tg_id = str(tg_id)
    delta = int(delta)
    with _lock:
        c = _connect()
        row = c.execute("SELECT coins FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        if row is None:
            now = _now()
            bal = max(0, delta)
            c.execute(
                "INSERT INTO users(tg_id, coins, created_at, last_seen) VALUES(?,?,?,?)",
                (tg_id, bal, now, now),
            )
        else:
            bal = max(0, int(row["coins"] or 0) + delta)
            c.execute("UPDATE users SET coins=? WHERE tg_id=?", (bal, tg_id))
        c.commit()
    return bal


def set_coins(tg_id, value: int) -> int:
    """Set an exact coin balance. Returns the balance."""
    tg_id = str(tg_id)
    bal = max(0, int(value))
    with _lock:
        c = _connect()
        if c.execute("SELECT 1 FROM users WHERE tg_id=?", (tg_id,)).fetchone():
            c.execute("UPDATE users SET coins=? WHERE tg_id=?", (bal, tg_id))
        else:
            now = _now()
            c.execute(
                "INSERT INTO users(tg_id, coins, created_at, last_seen) VALUES(?,?,?,?)",
                (tg_id, bal, now, now),
            )
        c.commit()
    return bal


def spend_coins(tg_id, amount: int) -> bool:
    """Deduct coins atomically. Returns False when the balance is too low."""
    tg_id = str(tg_id)
    amount = int(amount)
    if amount <= 0:
        return True
    with _lock:
        c = _connect()
        row = c.execute("SELECT coins FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        bal = int(row["coins"] or 0) if row else 0
        if bal < amount:
            return False
        c.execute("UPDATE users SET coins=? WHERE tg_id=?", (bal - amount, tg_id))
        c.commit()
    return True


def claim_bonus(tg_id, amount: int):
    """Give the daily bonus once per UTC day. Returns (claimed: bool, balance: int)."""
    tg_id = str(tg_id)
    amount = int(amount)
    today = _today()
    with _lock:
        c = _connect()
        row = c.execute("SELECT coins, last_bonus FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        if row is None:
            now = _now()
            c.execute(
                "INSERT INTO users(tg_id, coins, last_bonus, created_at, last_seen) VALUES(?,?,?,?,?)",
                (tg_id, amount, today, now, now),
            )
            c.commit()
            return True, amount
        if row["last_bonus"] == today:
            return False, int(row["coins"] or 0)
        bal = int(row["coins"] or 0) + amount
        c.execute("UPDATE users SET coins=?, last_bonus=? WHERE tg_id=?", (bal, today, tg_id))
        c.commit()
    return True, bal


def grant_bonus_all(amount: int) -> int:
    """Add coins to every user. Returns how many users got them."""
    amount = int(amount)
    with _lock:
        c = _connect()
        cur = c.execute("UPDATE users SET coins = COALESCE(coins, 0) + ?", (amount,))
        n = cur.rowcount
        c.commit()
    return n


def set_user_delay(tg_id, seconds):
    """Per-user capture delay override. None = use global default."""
    tg_id = str(tg_id)
    val = None if seconds is None else max(0, min(120, int(seconds)))
    with _lock:
        c = _connect()
        if c.execute("SELECT 1 FROM users WHERE tg_id=?", (tg_id,)).fetchone():
            c.execute("UPDATE users SET delay=? WHERE tg_id=?", (val, tg_id))
        else:
            now = _now()
            c.execute(
                "INSERT INTO users(tg_id, delay, coins, created_at, last_seen) VALUES(?,?,0,?,?)",
                (tg_id, val, now, now),
            )
        c.commit()


def effective_delay(link, owner_user=None) -> int:
    """Delay in seconds: link override -> user override -> global default."""
    try:
        if link and link.get("delay") is not None:
            return max(0, min(120, int(link["delay"])))
    except (TypeError, ValueError):
        pass
    if owner_user and owner_user.get("delay") is not None:
        try:
            return max(0, min(120, int(owner_user["delay"])))
        except (TypeError, ValueError):
            pass
    return max(0, min(120, get_int_setting("default_delay")))


# ---------------- links ----------------

def create_link(owner_tg_id, label=None, delay=None, mode="full", seconds=None,
                camera="user", max_uses=None) -> str:
    owner = str(owner_tg_id)
    d = None if delay is None else max(0, min(300, int(delay)))
    mode = mode if mode in ("full", "photo", "video", "burst") else "full"
    sec = None if seconds is None else max(5, min(300, int(seconds)))
    cam = camera if camera in ("user", "environment") else "user"
    mu = None if max_uses is None else max(1, min(1000, int(max_uses)))
    while True:
        code = "".join(secrets.choice(_ALPHABET) for _ in range(7))
        with _lock:
            c = _connect()
            if c.execute("SELECT 1 FROM links WHERE code=?", (code,)).fetchone():
                continue
            c.execute(
                "INSERT INTO links(code, owner_tg_id, label, delay, created_at, mode, seconds, camera, max_uses) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (code, owner, label, d, _now(), mode, sec, cam, mu),
            )
            c.commit()
            return code


def set_link_fields(code, **fields):
    allowed = {"label", "delay", "mode", "seconds", "camera", "max_uses", "enabled"}
    sets, args = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            args.append(v)
    if not sets:
        return
    args.append(code)
    with _lock:
        c = _connect()
        c.execute(f"UPDATE links SET {', '.join(sets)} WHERE code=?", args)
        c.commit()


def bump_link_use(code):
    """Count a real visitor opening the link. Disables one-shot / max-use links.
    Returns (uses, max_uses, disabled_now)."""
    with _lock:
        c = _connect()
        row = c.execute("SELECT uses, max_uses, enabled FROM links WHERE code=?", (code,)).fetchone()
        if not row:
            return 0, None, False
        uses = int(row["uses"] or 0) + 1
        max_uses = row["max_uses"]
        disabled = False
        c.execute("UPDATE links SET uses=? WHERE code=?", (uses, code))
        if max_uses is not None and uses >= int(max_uses) and row["enabled"]:
            c.execute("UPDATE links SET enabled=0 WHERE code=?", (code,))
            disabled = True
        c.commit()
    return uses, max_uses, disabled


def get_link(code):
    with _lock:
        row = _connect().execute("SELECT * FROM links WHERE code=?", (code,)).fetchone()
    return dict(row) if row else None


def list_links(owner_tg_id=None, limit=None):
    with _lock:
        c = _connect()
        sql = "SELECT * FROM links"
        args = []
        if owner_tg_id is not None:
            sql += " WHERE owner_tg_id=?"
            args.append(str(owner_tg_id))
        sql += " ORDER BY created_at DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        rows = c.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def toggle_link(code) -> int:
    with _lock:
        c = _connect()
        row = c.execute("SELECT enabled FROM links WHERE code=?", (code,)).fetchone()
        if not row:
            return 0
        newval = 0 if row["enabled"] else 1
        c.execute("UPDATE links SET enabled=? WHERE code=?", (newval, code))
        c.commit()
    return newval


def set_link_delay(code, seconds):
    val = None if seconds is None else max(0, min(300, int(seconds)))
    with _lock:
        c = _connect()
        c.execute("UPDATE links SET delay=? WHERE code=?", (val, code))
        c.commit()


def delete_link(code):
    with _lock:
        c = _connect()
        c.execute("DELETE FROM links WHERE code=?", (code,))
        c.commit()


def count_links_today(owner_tg_id) -> int:
    day = _today()
    with _lock:
        row = _connect().execute(
            "SELECT COUNT(*) AS n FROM links WHERE owner_tg_id=? AND created_at LIKE ?",
            (str(owner_tg_id), day + "%"),
        ).fetchone()
    return row["n"] if row else 0


# ---------------- visits / captures ----------------

def add_visit(code, ip, ua, device=None) -> int:
    import json as _json
    dev = _json.dumps(device or {}, ensure_ascii=False) if device is not None else None
    with _lock:
        c = _connect()
        cur = c.execute(
            "INSERT INTO visits(link_code, ip, ua, ts, granted, device) VALUES(?,?,?,?,0,?)",
            (code, ip, ua, _now(), dev),
        )
        c.execute("UPDATE links SET visits = visits + 1 WHERE code=?", (code,))
        c.commit()
        return cur.lastrowid


def set_visit_device(visit_id: int, device: dict):
    import json as _json
    with _lock:
        c = _connect()
        c.execute("UPDATE visits SET device=? WHERE id=?",
                  (_json.dumps(device or {}, ensure_ascii=False), visit_id))
        c.commit()


def mark_visit_granted(visit_id: int):
    with _lock:
        c = _connect()
        c.execute("UPDATE visits SET granted=1 WHERE id=?", (visit_id,))
        c.commit()


def list_visits(link_code=None, limit=100):
    with _lock:
        c = _connect()
        if link_code:
            rows = c.execute(
                "SELECT * FROM visits WHERE link_code=? ORDER BY id DESC LIMIT ?",
                (link_code, int(limit)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM visits ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
    return [dict(r) for r in rows]


def last_visit_device(link_code):
    with _lock:
        c = _connect()
        row = c.execute(
            "SELECT device, ip, ua FROM visits WHERE link_code=? AND device IS NOT NULL "
            "ORDER BY id DESC LIMIT 1", (link_code,)
        ).fetchone()
    return dict(row) if row else None


def add_capture(code, owner_tg_id, kind, path, size, meta=None) -> int:
    import json as _json
    meta_txt = _json.dumps(meta or {}, ensure_ascii=False)
    with _lock:
        c = _connect()
        cur = c.execute(
            "INSERT INTO captures(link_code, owner_tg_id, kind, path, size, ts, sent, meta) "
            "VALUES(?,?,?,?,?,?,0,?)",
            (code, owner_tg_id, kind, str(path), int(size), _now(), meta_txt),
        )
        c.execute("UPDATE links SET captures = captures + 1 WHERE code=?", (code,))
        c.commit()
        return cur.lastrowid


def mark_capture_sent(cid: int):
    with _lock:
        c = _connect()
        c.execute("UPDATE captures SET sent=1, last_error=NULL WHERE id=?", (cid,))
        c.commit()


def capture_result(cid: int, ok: bool, error=None):
    """Record one delivery attempt (ok=True -> sent; ok=False -> bump attempts)."""
    import time as _time
    with _lock:
        c = _connect()
        if ok:
            c.execute("UPDATE captures SET sent=1, last_error=NULL, last_try=? WHERE id=?",
                      (int(_time.time()), cid))
        else:
            c.execute(
                "UPDATE captures SET attempts=COALESCE(attempts,0)+1, last_error=?, last_try=? WHERE id=?",
                (str(error or "send failed")[:400], int(_time.time()), cid),
            )
        c.commit()


def reset_capture_retry(cid: int):
    with _lock:
        c = _connect()
        c.execute("UPDATE captures SET attempts=0, sent=0, last_try=0, last_error=NULL WHERE id=?", (cid,))
        c.commit()


def pending_captures():
    """Captures that still need to be delivered to the owner (for the retry worker)."""
    with _lock:
        rows = _connect().execute(
            "SELECT * FROM captures WHERE sent=0 ORDER BY id ASC LIMIT 200"
        ).fetchall()
    return [dict(r) for r in rows]


def list_captures(limit=300, link_code=None):
    with _lock:
        c = _connect()
        if link_code:
            rows = c.execute(
                "SELECT * FROM captures WHERE link_code=? ORDER BY id DESC LIMIT ?",
                (link_code, int(limit)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM captures ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
    return [dict(r) for r in rows]


def get_capture(cid: int):
    with _lock:
        row = _connect().execute("SELECT * FROM captures WHERE id=?", (cid,)).fetchone()
    return dict(row) if row else None


def delete_capture(cid: int):
    row = get_capture(cid)
    if row:
        try:
            import os as _os
            _os.unlink(row["path"])
        except Exception:
            pass
    with _lock:
        c = _connect()
        c.execute("DELETE FROM captures WHERE id=?", (cid,))
        c.commit()


def stats():
    with _lock:
        c = _connect()
        return {
            "users": c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"],
            "links": c.execute("SELECT COUNT(*) AS n FROM links").fetchone()["n"],
            "visits": c.execute("SELECT COUNT(*) AS n FROM visits").fetchone()["n"],
            "captures": c.execute("SELECT COUNT(*) AS n FROM captures").fetchone()["n"],
            "banned": c.execute("SELECT COUNT(*) AS n FROM users WHERE banned=1").fetchone()["n"],
            "premium": c.execute("SELECT COUNT(*) AS n FROM users WHERE premium=1").fetchone()["n"],
            "pending": c.execute("SELECT COUNT(*) AS n FROM captures WHERE sent=0").fetchone()["n"],
        }
