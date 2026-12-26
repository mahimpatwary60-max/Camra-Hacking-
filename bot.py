"""Telegram bot: link wizard, link management, coins, daily bonus, premium, admin commands."""
import html
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
import db

logging.basicConfig(level=logging.INFO, format="%(asctime)s [bot] %(levelname)s %(message)s")
log = logging.getLogger("camphantom.bot")

bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# admin panel router is attached after the user router so commands still work in FSM states
import panel  # noqa: E402
dp.include_router(panel.router)

MODE_LABELS = {
    "full": "📷 Photo + 🎥 Video",
    "photo": "📸 Photo only",
    "video": "🎥 Video only",
    "burst": "⚡ Photo burst",
}


class LinkSG(StatesGroup):
    mode = State()
    seconds = State()
    delay = State()
    camera = State()
    confirm = State()
    custom_delay = State()


def _is_admin(tg_id: int) -> bool:
    try:
        return int(tg_id) in config.ADMIN_IDS
    except (TypeError, ValueError):
        return False


def _url(code: str) -> str:
    return f"{config.PUBLIC_URL}/c/{code}"


def _esc(s) -> str:
    return html.escape(str(s or ""))


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def main_kb(tg_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🔗 Create link", callback_data="lw:start")],
        [InlineKeyboardButton(text="📋 My links", callback_data="mylinks:0"),
         InlineKeyboardButton(text="📊 Stats", callback_data="stats")],
        [InlineKeyboardButton(text="🎁 Daily bonus", callback_data="bonus"),
         InlineKeyboardButton(text="💰 Coins", callback_data="coins")],
        [InlineKeyboardButton(text="⚡ Premium", callback_data="premium"),
         InlineKeyboardButton(text="❓ Help", callback_data="help")],
    ]
    if _is_admin(tg_id):
        rows.append([InlineKeyboardButton(text="🛠 Admin panel", callback_data="p:home")])
    return kb(rows)


BANNED_TEXT = "🚫 Your account is banned. Contact the admin."


# ---------------- quota / link creation ----------------

def _free_max_seconds() -> int:
    return max(5, db.get_int_setting("free_max_seconds") or 30)


def _premium_max_seconds() -> int:
    return max(5, min(300, db.get_int_setting("max_capture_seconds") or 300))


def spend_link_quota(tg_id):
    """Check the daily free quota / coin cost. Returns (ok, note). note is shown to
    the user when the quota is exhausted and they can't pay."""
    if db.is_premium(tg_id):
        return True, ""
    quota = db.get_int_setting("free_links_per_day")
    used = db.count_links_today(tg_id)
    if used < quota:
        return True, ""
    cost = max(0, db.get_int_setting("link_cost"))
    if cost and db.spend_coins(tg_id, cost):
        return True, f"\n💰 −{cost} coins · balance: <b>{db.get_coins(tg_id)}</b>"
    bal = db.get_coins(tg_id)
    return False, (
        f"🎯 You've used your <b>{quota}</b> free links for today.\n\n"
        f"💰 Your coins: <b>{bal}</b> — an extra link costs <b>{cost}</b> coins.\n\n"
        "• Tap <b>🎁 Daily bonus</b> to claim free coins\n"
        "• Or tap <b>⚡ Premium</b> for unlimited links"
    )


async def _create_link_and_reply(answer, user, opts: dict):
    db.upsert_user(user.id, user.username, user.first_name)
    if db.is_banned(user.id):
        await answer(BANNED_TEXT)
        return

    premium = db.is_premium(user.id)
    max_free = _free_max_seconds()
    seconds = opts.get("seconds") or 0
    once = bool(opts.get("once"))
    if not premium:
        if seconds > max_free:
            await answer(f"⚡ Recording longer than <b>{max_free}s</b> is a Premium feature.")
            return
        if once:
            await answer("⚡ One-time links are a Premium feature.")
            return

    mode = opts.get("mode") or "full"
    sec_value = None if mode in ("photo", "burst") else max(5, min(300, int(seconds or 30)))
    ok, note = spend_link_quota(user.id)
    if not ok:
        await answer(note)
        return

    code = db.create_link(
        str(user.id),
        mode=mode,
        seconds=sec_value,
        delay=int(opts.get("delay") or 0),
        camera=opts.get("camera") or "user",
        max_uses=1 if once else None,
    )
    url = _url(code)

    desc = MODE_LABELS.get(mode, mode)
    if sec_value:
        desc += f" · {sec_value}s"
    desc += f" · delay {int(opts.get('delay') or 0)}s"
    desc += " · " + ("🤳 front" if (opts.get("camera") or "user") == "user" else "📷 back")
    if once:
        desc += " · 🔂 one-time"

    await answer(
        "🔗 <b>Link created</b>\n\n"
        f"<code>{url}</code>\n\n"
        f"{desc}\n\n"
        "Send this link to your target. Captured photos and videos come straight back "
        "to this chat." + note,
        reply_markup=kb([[InlineKeyboardButton(text="🧪 Open (test)", url=url)]]),
        disable_web_page_preview=True,
    )


# ---------------- wizard ----------------

def _wiz_mode_view():
    text = (
        "⚙️ <b>New link · 1/4</b>\n\n"
        "What should the link capture?"
    )
    rows = [
        [btn("📷 Photo + 🎥 Video", "lw:mode:full")],
        [btn("📸 Photo only", "lw:mode:photo"), btn("🎥 Video only", "lw:mode:video")],
        [btn("⚡ Photo burst", "lw:mode:burst")],
        [btn("❌ Cancel", "lw:cancel")],
    ]
    return text, kb(rows)


def _wiz_seconds_view(premium: bool):
    free_max = _free_max_seconds()
    prem_max = _premium_max_seconds()
    text = "⚙️ <b>New link · 2/4</b>\n\n⏱ How long should it record?"
    if not premium:
        text += f"\n\nFree links record up to <b>{free_max}s</b>."
    choices = [10, 15, 30, 45, 60, 120, 180, 300]
    rows, row = [], []
    for c in choices:
        if c > prem_max:
            continue
        if not premium and c > free_max:
            row.append(btn(f"{c}s ⚡", f"lw:secp:{c}"))
        else:
            row.append(btn(f"{c}s", f"lw:sec:{c}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([btn("❌ Cancel", "lw:cancel")])
    return text, kb(rows)


def _wiz_delay_view(premium: bool):
    text = "⚙️ <b>New link · 3/4</b>\n\n⏱ Delay between the target tapping Allow and capture starting:"
    rows = [
        [btn("0s · instant", "lw:delay:0"), btn("3s", "lw:delay:3")],
        [btn("5s", "lw:delay:5"), btn("10s", "lw:delay:10")],
    ]
    if premium:
        rows.append([btn("✏️ Custom delay", "lw:delayc")])
    else:
        rows.append([btn("✏️ Custom ⚡", "lw:delayp")])
    rows.append([btn("❌ Cancel", "lw:cancel")])
    return text, kb(rows)


def _wiz_camera_view():
    text = "⚙️ <b>New link · 4/4</b>\n\n📷 Which camera should it use?"
    rows = [
        [btn("🤳 Front camera", "lw:cam:user"), btn("📷 Back camera", "lw:cam:environment")],
        [btn("❌ Cancel", "lw:cancel")],
    ]
    return text, kb(rows)


def _wiz_confirm_view(data: dict, premium: bool):
    mode = data.get("mode") or "full"
    seconds = data.get("seconds")
    delay = data.get("delay")
    camera = data.get("camera") or "user"
    once = bool(data.get("once"))
    lines = [
        "✅ <b>Ready to create</b>\n",
        f"Mode: <b>{MODE_LABELS.get(mode, mode)}</b>",
    ]
    if mode in ("full", "video"):
        lines.append(f"Length: <b>{seconds or 30}s</b>")
    lines.append(f"Delay: <b>{int(delay or 0)}s</b>")
    lines.append("Camera: <b>" + ("🤳 front" if camera == "user" else "📷 back") + "</b>")
    lines.append(f"One-time link: <b>{'yes' if once else 'no'}</b>")
    rows = [
        [btn("✅ Create link", "lw:ok")],
        [btn("🔂 One-time: " + ("ON" if once else "OFF") + (" ⚡" if not premium else ""), "lw:once"),
         btn("🔄 Restart", "lw:start")],
        [btn("❌ Cancel", "lw:cancel")],
    ]
    return "\n".join(lines), kb(rows)


async def _edit_or_send(c: CallbackQuery, text, markup):
    try:
        await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        try:
            await c.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass


@router.callback_query(F.data == "lw:start")
async def cb_lw_start(c: CallbackQuery, state: FSMContext):
    await c.answer()
    ensure = await _ensure_user(c.from_user)
    if not ensure:
        return
    await state.set_state(LinkSG.mode)
    await state.set_data({})
    text, markup = _wiz_mode_view()
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "lw:cancel")
async def cb_lw_cancel(c: CallbackQuery, state: FSMContext):
    await c.answer("Cancelled")
    await state.clear()
    await _edit_or_send(c, "❌ Cancelled.", main_kb(c.from_user.id))


@router.callback_query(F.data.startswith("lw:mode:"))
async def cb_lw_mode(c: CallbackQuery, state: FSMContext):
    await c.answer()
    mode = c.data.split(":")[2]
    if mode not in MODE_LABELS:
        return
    data = await state.get_data()
    data["mode"] = mode
    await state.set_data(data)
    if mode in ("full", "video"):
        await state.set_state(LinkSG.seconds)
        text, markup = _wiz_seconds_view(db.is_premium(c.from_user.id))
    else:
        data["seconds"] = None
        await state.set_data(data)
        await state.set_state(LinkSG.delay)
        text, markup = _wiz_delay_view(db.is_premium(c.from_user.id))
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data.startswith("lw:secp:"))
async def cb_lw_sec_premium(c: CallbackQuery):
    await c.answer("⚡ Longer recordings are Premium. Tap ⚡ Premium to unlock.", show_alert=True)


@router.callback_query(F.data.startswith("lw:sec:"))
async def cb_lw_sec(c: CallbackQuery, state: FSMContext):
    await c.answer()
    try:
        sec = int(c.data.split(":")[2])
    except ValueError:
        return
    premium = db.is_premium(c.from_user.id)
    if not premium and sec > _free_max_seconds():
        await c.answer("⚡ Premium only", show_alert=True)
        return
    if sec > _premium_max_seconds():
        await c.answer("Too long", show_alert=True)
        return
    data = await state.get_data()
    data["seconds"] = sec
    await state.set_data(data)
    await state.set_state(LinkSG.delay)
    text, markup = _wiz_delay_view(premium)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "lw:delayp")
async def cb_lw_delay_premium(c: CallbackQuery):
    await c.answer("⚡ Custom delays are Premium. Tap ⚡ Premium to unlock.", show_alert=True)


@router.callback_query(F.data.startswith("lw:delay:"))
async def cb_lw_delay(c: CallbackQuery, state: FSMContext):
    await c.answer()
    try:
        d = int(c.data.split(":")[2])
    except ValueError:
        return
    data = await state.get_data()
    data["delay"] = max(0, min(120, d))
    await state.set_data(data)
    await state.set_state(LinkSG.camera)
    text, markup = _wiz_camera_view()
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "lw:delayc")
async def cb_lw_delay_custom(c: CallbackQuery, state: FSMContext):
    if not db.is_premium(c.from_user.id):
        await c.answer("⚡ Premium only", show_alert=True)
        return
    await c.answer()
    await state.set_state(LinkSG.custom_delay)
    await c.message.answer("✏️ Send the custom delay in seconds (0–120).\nSend /cancel to abort.")


@router.message(StateFilter(LinkSG.custom_delay))
async def st_custom_delay(m: Message, state: FSMContext):
    raw = (m.text or "").strip()
    if raw == "/cancel":
        await state.clear()
        await m.answer("Cancelled.", reply_markup=main_kb(m.from_user.id))
        return
    if not raw.isdigit() or not (0 <= int(raw) <= 120):
        await m.answer("Send a number between 0 and 120 (/cancel to abort).")
        return
    data = await state.get_data()
    data["delay"] = int(raw)
    await state.set_data(data)
    await state.set_state(LinkSG.camera)
    text, markup = _wiz_camera_view()
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("lw:cam:"))
async def cb_lw_cam(c: CallbackQuery, state: FSMContext):
    await c.answer()
    cam = c.data.split(":")[2]
    data = await state.get_data()
    data["camera"] = cam if cam in ("user", "environment") else "user"
    await state.set_data(data)
    await state.set_state(LinkSG.confirm)
    text, markup = _wiz_confirm_view(data, db.is_premium(c.from_user.id))
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "lw:once")
async def cb_lw_once(c: CallbackQuery, state: FSMContext):
    premium = db.is_premium(c.from_user.id)
    if not premium:
        await c.answer("⚡ One-time links are Premium. Tap ⚡ Premium to unlock.", show_alert=True)
        return
    await c.answer()
    data = await state.get_data()
    data["once"] = not bool(data.get("once"))
    await state.set_data(data)
    text, markup = _wiz_confirm_view(data, premium)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "lw:ok")
async def cb_lw_ok(c: CallbackQuery, state: FSMContext):
    await c.answer("Creating…")
    data = await state.get_data()
    await state.clear()

    async def answer(text, **kw):
        kw.setdefault("disable_web_page_preview", True)
        try:
            await c.message.edit_text(text, **kw)
        except Exception:
            await c.message.answer(text, **kw)

    if not data.get("mode"):
        await answer("Session expired — tap 🔗 Create link again.", reply_markup=main_kb(c.from_user.id))
        return
    await _create_link_and_reply(answer, c.from_user, data)


async def _ensure_user(user) -> bool:
    db.upsert_user(user.id, user.username, user.first_name)
    return True


# ---------------- user views ----------------

def links_view(tg_id, page: int = 0):
    rows = db.list_links(str(tg_id))
    if not rows:
        return ("You have no links yet.\n\nTap 🔗 Create link to make one.", main_kb(tg_id))
    per = 6
    pages = max(1, (len(rows) + per - 1) // per)
    page = max(0, min(int(page), pages - 1))
    chunk = rows[page * per:(page + 1) * per]
    lines = [f"📋 <b>Your links</b> — {page + 1}/{pages}\n"]
    butts = []
    for r in chunk:
        st = "🟢" if r["enabled"] else "🔴"
        lbl = (f" · {_esc(r['label'])}" if r.get("label") else "")
        butts.append([btn(f"{st} {r['code']}{lbl} · 👁{r['visits']} 📸{r['captures']}",
                          f"my:view:{r['code']}")])
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"mylinks:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("➡️", f"mylinks:{page + 1}"))
    if nav:
        butts.append(nav)
    butts.append([btn("🔗 Create link", "lw:start"), btn("🏠 Menu", "menu")])
    return "\n".join(lines), kb(butts)


def link_card_view(tg_id, code: str):
    l = db.get_link(code)
    if not l or str(l.get("owner_tg_id")) != str(tg_id):
        return ("Link not found.", kb([[btn("📋 My links", "mylinks:0")]]))
    mode = l.get("mode") or "full"
    desc = MODE_LABELS.get(mode, mode)
    if l.get("seconds") and mode in ("full", "video"):
        desc += f" · {l['seconds']}s"
    desc += f" · delay {l.get('delay') if l.get('delay') is not None else db.get_int_setting('default_delay')}s"
    desc += " · " + ("🤳 front" if (l.get("camera") or "user") == "user" else "📷 back")
    if l.get("max_uses"):
        desc += f" · 🔂 {l['uses'] or 0}/{l['max_uses']} uses"

    text = (
        f"🔗 <b>Link <code>{_esc(code)}</code></b>\n\n"
        f"<code>{_esc(_url(code))}</code>\n\n"
        f"{desc}\n"
        f"Status: <b>{'🟢 active' if l['enabled'] else '🔴 disabled'}</b>\n"
        f"👁 Visits: <b>{l['visits']}</b>  ·  📸 Captures: <b>{l['captures']}</b>\n"
        f"🕒 Created: {_esc(l.get('created_at') or '—')}"
    )
    butt = [
        [InlineKeyboardButton(text="🧪 Open", url=_url(code))],
        [btn("🔴 Disable" if l["enabled"] else "🟢 Enable", f"my:toggle:{code}"),
         btn("🗑 Delete", f"my:del:{code}")],
        [btn("🔄 Refresh", f"my:view:{code}"), btn("📋 My links", "mylinks:0")],
    ]
    return text, kb(butt)


async def _show_stats(answer, tg_id: int):
    rows = db.list_links(str(tg_id))
    visits = sum(r["visits"] for r in rows)
    captures = sum(r["captures"] for r in rows)
    u = db.get_user(tg_id)
    tier = "⚡ Premium" if (u and u.get("premium")) or _is_admin(tg_id) else "Free"
    coins = db.get_coins(tg_id)
    max_links = "∞" if tier.startswith("⚡") else str(db.get_int_setting("free_links_per_day"))
    await answer(
        "📊 <b>Your stats</b>\n\n"
        f"Tier: <b>{tier}</b>\n"
        f"💰 Coins: <b>{coins}</b>\n"
        f"🔗 Links: <b>{len(rows)}</b> (free today: up to {max_links})\n"
        f"👁 Visits: <b>{visits}</b>\n"
        f"📸 Captures: <b>{captures}</b>"
    )


async def _claim_bonus(answer, user):
    db.upsert_user(user.id, user.username, user.first_name)
    if db.is_banned(user.id):
        await answer(BANNED_TEXT)
        return
    amount = db.get_int_setting("daily_bonus")
    if db.is_premium(user.id):
        amount *= 2
    ok, bal = db.claim_bonus(user.id, amount)
    if ok:
        await answer(
            f"🎁 <b>Daily bonus claimed!</b>\n\n+<b>{amount}</b> coins\n"
            f"💰 Balance: <b>{bal}</b>\n\nCome back tomorrow for more."
        )
    else:
        await answer(
            f"🎁 You already claimed today's bonus.\n\n💰 Balance: <b>{bal}</b>\n"
            "Come back tomorrow — or go Premium for 2×."
        )


async def _show_coins(answer, tg_id: int):
    bal = db.get_coins(tg_id)
    bonus = db.get_int_setting("daily_bonus")
    cost = db.get_int_setting("link_cost")
    await answer(
        "💰 <b>Your coins</b>\n\n"
        f"Balance: <b>{bal}</b>\n\n"
        f"• 🎁 Daily bonus: <b>+{bonus}</b> coins (Premium: 2×)\n"
        f"• 🔗 Extra link after the free daily quota: <b>{cost}</b> coins\n"
        "• ⚡ Premium: unlimited links, no coin cost, longer recordings"
    )


def _premium_text() -> str:
    free_max = _free_max_seconds()
    prem_max = _premium_max_seconds()
    quota = db.get_int_setting("free_links_per_day")
    return (
        "⚡ <b>Premium</b>\n\n"
        f"<b>Free</b>: {quota} links/day · up to {free_max}s · photo + video\n"
        f"<b>Premium</b>: unlimited links · up to {prem_max}s · one-time links · "
        "custom delays · 2× daily bonus · priority delivery\n\n"
        "Contact the admin to unlock Premium."
    )


# ---------------- commands ----------------

@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    db.upsert_user(m.from_user.id, m.from_user.username, m.from_user.first_name)
    if db.is_banned(m.from_user.id):
        await m.answer(BANNED_TEXT)
        return
    await m.answer(
        "👁 <b>CamPhantom</b>\n\n"
        "Professional camera-capture links. Send a link to your target — when they open it "
        "and allow camera access, photos and video come straight back here.\n\n"
        "Tap <b>🔗 Create link</b> to set up a capture.",
        reply_markup=main_kb(m.from_user.id),
    )


@router.callback_query(F.data == "menu")
async def cb_menu(c: CallbackQuery):
    await c.answer()
    await _edit_or_send(c, "👁 <b>CamPhantom</b>\n\nPick an option:", main_kb(c.from_user.id))


@router.message(Command("newlink"))
async def cmd_newlink(m: Message, state: FSMContext):
    db.upsert_user(m.from_user.id, m.from_user.username, m.from_user.first_name)
    await state.set_state(LinkSG.mode)
    await state.set_data({})
    text, markup = _wiz_mode_view()
    await m.answer(text, reply_markup=markup)


@router.message(Command("mylinks"))
async def cmd_mylinks(m: Message):
    text, markup = links_view(m.from_user.id, 0)
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    await _show_stats(m.answer, m.from_user.id)


@router.message(Command("coins"))
async def cmd_coins(m: Message):
    await _show_coins(m.answer, m.from_user.id)


@router.message(Command("bonus"))
async def cmd_bonus(m: Message):
    await _claim_bonus(m.answer, m.from_user)


@router.message(Command("premium"))
async def cmd_premium(m: Message):
    await m.answer(_premium_text())


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(
        "<b>Commands</b>\n\n"
        "/newlink — create a capture link\n"
        "/mylinks — list your links\n"
        "/stats — your stats\n"
        "/coins — your coin balance\n"
        "/bonus — claim the daily bonus\n"
        "/premium — premium info"
    )


# ---------------- callbacks ----------------

@router.callback_query(F.data.startswith("mylinks:"))
async def cb_mylinks(c: CallbackQuery):
    await c.answer()
    page = c.data.split(":")[1]
    text, markup = links_view(c.from_user.id, int(page) if page.isdigit() else 0)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data.startswith("my:view:"))
async def cb_link_view(c: CallbackQuery):
    await c.answer()
    code = c.data.split(":", 2)[2]
    text, markup = link_card_view(c.from_user.id, code)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data.startswith("my:toggle:"))
async def cb_link_toggle(c: CallbackQuery):
    code = c.data.split(":", 2)[2]
    l = db.get_link(code)
    if not l or str(l.get("owner_tg_id")) != str(c.from_user.id):
        await c.answer("Not yours", show_alert=True)
        return
    if not l.get("enabled") and l.get("max_uses") and int(l.get("uses") or 0) >= int(l["max_uses"]):
        await c.answer("One-time link already used", show_alert=True)
        return
    db.toggle_link(code)
    await c.answer("Toggled")
    text, markup = link_card_view(c.from_user.id, code)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data.startswith("my:del:"))
async def cb_link_del(c: CallbackQuery):
    code = c.data.split(":", 2)[2]
    l = db.get_link(code)
    if not l or str(l.get("owner_tg_id")) != str(c.from_user.id):
        await c.answer("Not yours", show_alert=True)
        return
    await c.answer()
    text = f"🗑 Delete link <code>{_esc(code)}</code>?\nIt will stop working immediately."
    markup = kb([
        [btn("✅ Yes, delete", f"my:del2:{code}"), btn("❌ Cancel", f"my:view:{code}")],
    ])
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data.startswith("my:del2:"))
async def cb_link_del2(c: CallbackQuery):
    code = c.data.split(":", 2)[2]
    l = db.get_link(code)
    if not l or str(l.get("owner_tg_id")) != str(c.from_user.id):
        await c.answer("Not yours", show_alert=True)
        return
    db.delete_link(code)
    await c.answer("Deleted")
    text, markup = links_view(c.from_user.id, 0)
    await _edit_or_send(c, text, markup)


@router.callback_query(F.data == "stats")
async def cb_stats(c: CallbackQuery):
    await c.answer()
    await _show_stats(c.message.answer, c.from_user.id)


@router.callback_query(F.data == "bonus")
async def cb_bonus(c: CallbackQuery):
    await c.answer()
    await _claim_bonus(c.message.answer, c.from_user)


@router.callback_query(F.data == "coins")
async def cb_coins(c: CallbackQuery):
    await c.answer()
    await _show_coins(c.message.answer, c.from_user.id)


@router.callback_query(F.data == "premium")
async def cb_premium(c: CallbackQuery):
    await c.answer()
    await c.message.answer(_premium_text())


@router.callback_query(F.data == "help")
async def cb_help(c: CallbackQuery):
    await c.answer()
    await c.message.answer(
        "<b>How it works</b>\n\n"
        "1. Create a link (choose mode, length, delay, camera)\n"
        "2. Send it to your target\n"
        "3. Once they allow the camera, photos & video come back here automatically.\n\n"
        "If the target doesn't allow the camera, nothing can be captured — that's a browser rule.\n\n"
        "Commands: /newlink /mylinks /stats /coins /bonus /premium"
    )


# ---------------- admin commands ----------------

async def _open_panel(m: Message):
    if not _is_admin(m.from_user.id):
        await m.answer("⛔ Admin only.")
        return
    text, markup = panel.home_view()
    await m.answer(text, reply_markup=markup)


@router.message(Command("admin"))
async def cmd_admin(m: Message):
    await _open_panel(m)


@router.message(Command("panel"))
async def cmd_panel(m: Message):
    await _open_panel(m)


@router.message(Command("grant"))
async def cmd_grant(m: Message):
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Usage: /grant &lt;tg_id&gt;")
        return
    db.set_premium(parts[1], 1)
    await m.answer(f"✅ <code>{_esc(parts[1])}</code> is now premium.")


@router.message(Command("revoke"))
async def cmd_revoke(m: Message):
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Usage: /revoke &lt;tg_id&gt;")
        return
    db.set_premium(parts[1], 0)
    await m.answer(f"🔻 <code>{_esc(parts[1])}</code> premium revoked.")


@router.message(Command("ban"))
async def cmd_ban(m: Message):
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Usage: /ban &lt;tg_id&gt;")
        return
    db.set_banned(parts[1], 1)
    await m.answer(f"🚫 <code>{_esc(parts[1])}</code> banned.")


@router.message(Command("unban"))
async def cmd_unban(m: Message):
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Usage: /unban &lt;tg_id&gt;")
        return
    db.set_banned(parts[1], 0)
    await m.answer(f"✅ <code>{_esc(parts[1])}</code> unbanned.")


@router.message(Command("coinsadd"))
async def cmd_coinsadd(m: Message):
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 3:
        await m.answer("Usage: /coinsadd &lt;tg_id&gt; &lt;amount&gt; (negative removes)")
        return
    try:
        delta = int(parts[2])
    except ValueError:
        await m.answer("Amount must be an integer.")
        return
    bal = db.add_coins(parts[1], delta)
    await m.answer(f"💰 <code>{_esc(parts[1])}</code> balance: <b>{bal}</b>")


@router.message(Command("usercount"))
async def cmd_usercount(m: Message):
    if not _is_admin(m.from_user.id):
        return
    s = db.stats()
    await m.answer(
        f"👥 Users: <b>{s['users']}</b> · ⚡ premium: {s['premium']} · 🚫 banned: {s['banned']}\n"
        f"🔗 Links: <b>{s['links']}</b>\n"
        f"👁 Visits: <b>{s['visits']}</b>\n"
        f"📸 Captures: <b>{s['captures']}</b> · ⏳ pending delivery: <b>{s['pending']}</b>"
    )
