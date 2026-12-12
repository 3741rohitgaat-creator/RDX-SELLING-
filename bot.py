import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# --------------------- CONFIG (set these as Railway Variables) ---------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = [int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))]
UPI_ID = os.getenv("UPI_ID", "yourname@upi")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@your_support")
FORCE_CHANNEL = os.getenv("FORCE_CHANNEL", "")  # @mychannel  or private channel ID like -1001234567890
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "")  # invite link, e.g. https://t.me/+AbCdEf (best for private)
DB_PATH = os.getenv("DB_PATH", "shop.db")  # on Railway use /data/shop.db with a Volume
# ------------------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO)
router = Router()

# ------------------------------------ DATABASE ------------------------------------
os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT, banned INTEGER DEFAULT 0, joined TEXT);
CREATE TABLE IF NOT EXISTS products(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price REAL, description TEXT);
CREATE TABLE IF NOT EXISTS stock(
    id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, content TEXT,
    status TEXT DEFAULT 'available');
CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
    product_id INTEGER, product_name TEXT, price REAL, stock_id INTEGER,
    utr TEXT UNIQUE, proof TEXT, status TEXT DEFAULT 'pending',
    content TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""
)
db.commit()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def is_admin(uid):
    return uid in ADMIN_IDS


def esc(s):
    """Escape text for Telegram HTML mode."""
    return html.escape(str(s if s is not None else ""), quote=False)


def get_setting(key, default=""):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key, value):
    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))
    db.commit()


def del_setting(key):
    db.execute("DELETE FROM settings WHERE key=?", (key,))
    db.commit()


def stock_count(pid):
    return db.execute(
        "SELECT COUNT(*) c FROM stock WHERE product_id=? AND status='available'", (pid,)
    ).fetchone()["c"]


# --------------------------------- PREMIUM EMOJIS ---------------------------------
# slot -> normal emoji shown when no premium emoji is set (or user has no Premium)
EMOJI = {
    "lock": "🔒", "ok": "✅", "no": "❌", "shop": "🛒", "orders": "📦", "help": "🆘",
    "card": "💳", "money": "💵", "key": "🔑", "wait": "⏳", "wave": "👋",
    "camera": "📸", "tag": "📌", "warn": "⚠️", "party": "🎉", "bell": "📣",
    "back": "⬅️", "channel": "📢",
}


def E(slot):
    """Return the premium emoji for a slot if the admin set one, else the normal emoji."""
    eid = get_setting(f"emoji:{slot}")
    fb = EMOJI[slot]
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>' if eid else fb


def fancy():
    return get_setting("fancy_buttons", "on") == "on"


def btn(b, text, slot=None, style=None, **kw):
    """Add a button. style = primary (blue) / success (green) / danger (red).
    If the admin set a premium emoji for `slot`, it is shown as the button icon;
    otherwise the normal emoji is put in front of the text."""
    extra = {}
    label = text
    if style and fancy():
        extra["style"] = style
    eid = get_setting(f"emoji:{slot}") if (slot and fancy()) else ""
    if eid:
        extra["icon_custom_emoji_id"] = eid
    elif slot:
        label = f"{EMOJI[slot]} {text}"
    b.button(text=label, **extra, **kw)


# ----------------------------------- FORCE JOIN -----------------------------------
def norm_channel(ch):
    """Accepts @name, name, t.me link, or numeric ID (with or without -100)."""
    ch = (ch or "").strip()
    if not ch:
        return ""
    if "t.me/+" in ch or "joinchat" in ch:
        return ""  # invite links can't be used to check membership; use the numeric ID
    if "t.me/" in ch:
        ch = "@" + ch.rstrip("/").split("/")[-1]
    if ch.lstrip("-").isdigit():
        digits = ch.lstrip("-")
        return ch if ch.startswith("-100") else "-100" + digits
    return ch if ch.startswith("@") else "@" + ch


def channel_ref(ch):
    ch = norm_channel(ch)
    return int(ch) if ch.lstrip("-").isdigit() else ch


def current_channel():
    return norm_channel(get_setting("channel", FORCE_CHANNEL))


def static_channel_url():
    """Channel link without calling Telegram (used for the menu button)."""
    link = get_setting("channel_link", CHANNEL_LINK)
    if link:
        return link
    ch = current_channel()
    return f"https://t.me/{ch.lstrip('@')}" if ch.startswith("@") else ""


async def channel_url(bot: Bot):
    link = get_setting("channel_link", CHANNEL_LINK)
    if link:
        return link
    ch = current_channel()
    if ch.startswith("@"):
        return f"https://t.me/{ch.lstrip('@')}"
    try:  # private channel: ask Telegram (bot must be admin with invite permission)
        chat = await bot.get_chat(channel_ref(ch))
        if chat.username:
            return f"https://t.me/{chat.username}"
        if chat.invite_link:
            return chat.invite_link
        return await bot.export_chat_invite_link(channel_ref(ch))
    except Exception as e:
        logging.warning("Could not get channel link: %s", e)
        return ""


async def is_joined(bot: Bot, uid: int) -> bool:
    ch = current_channel()
    if not ch:
        return True
    try:
        m = await bot.get_chat_member(channel_ref(ch), uid)
        return m.status in ("member", "administrator", "creator")
    except Exception as e:
        logging.warning("Join check failed (is the bot ADMIN in the channel? right ID?): %s", e)
        return False


ADMIN_COMMANDS = {
    "admin", "addproduct", "editname", "editprice", "editdesc", "delproduct", "products",
    "addstock", "pending", "stats", "setupi", "setqr", "setchannel", "setchannellink",
    "checkchannel", "emojis", "setemoji", "delemoji", "broadcast", "ban", "unban",
    "announce", "fancybuttons",
}


class Gate(BaseMiddleware):
    """Runs before every message/button: registers user, blocks banned users, enforces channel join."""

    async def __call__(self, handler, event, data):
        user = event.from_user
        db.execute(
            "INSERT OR IGNORE INTO users(id, username, joined) VALUES(?,?,?)",
            (user.id, user.username, now()),
        )
        db.commit()
        if is_admin(user.id):
            return await handler(event, data)

        if isinstance(event, Message) and event.text and event.text.startswith("/"):
            cmd = event.text.split()[0][1:].split("@")[0].lower()
            if cmd in ADMIN_COMMANDS:
                await event.answer(
                    f"⛔ You are not an admin.\nYour Telegram ID is: <code>{user.id}</code>\n\n"
                    "Put this number in Railway → Variables → ADMIN_IDS, then redeploy."
                )
                return
            if cmd == "myid":
                return await handler(event, data)

        row = db.execute("SELECT banned FROM users WHERE id=?", (user.id,)).fetchone()
        if row and row["banned"]:
            if isinstance(event, CallbackQuery):
                await event.answer("🚫 You are banned.", show_alert=True)
            else:
                await event.answer("🚫 You are banned.")
            return

        if isinstance(event, CallbackQuery) and event.data == "verify":
            return await handler(event, data)

        if not await is_joined(data["bot"], user.id):
            b = InlineKeyboardBuilder()
            url = await channel_url(data["bot"])
            if url:
                btn(b, "Join Channel", "channel", "primary", url=url)
            btn(b, "I've Joined", "ok", "success", callback_data="verify")
            b.adjust(1)
            text = f"{E('lock')} You must join our channel to use this bot.\n\nJoin, then tap “I've Joined”."
            if isinstance(event, CallbackQuery):
                await event.message.answer(text, reply_markup=b.as_markup())
                await event.answer()
            else:
                await event.answer(text, reply_markup=b.as_markup())
            return
        return await handler(event, data)


router.message.outer_middleware(Gate())
router.callback_query.outer_middleware(Gate())


# ------------------------------------ HELPERS -------------------------------------
def main_menu():
    b = InlineKeyboardBuilder()
    btn(b, "Shop", "shop", "primary", callback_data="shop")
    btn(b, "My Orders", "orders", callback_data="orders")
    btn(b, "Support", "help", callback_data="support")
    rows = [2, 1]
    cu = static_channel_url()
    if cu:
        btn(b, "Updates Channel", "channel", url=cu)
        rows.append(1)
    b.adjust(*rows)
    return b.as_markup()


def back_kb(target="menu"):
    b = InlineKeyboardBuilder()
    btn(b, "Back", "back", callback_data=target)
    return b.as_markup()


async def show(cb: CallbackQuery, text: str, kb=None):
    """Edit the message; if it can't be edited (e.g. it's a photo), delete and resend."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        try:
            await cb.message.delete()
        except Exception:
            pass
        await cb.message.answer(text, reply_markup=kb)


# ------------------------------------- USER SIDE ----------------------------------
class Pay(StatesGroup):
    proof = State()
    utr = State()


def product_view(pid):
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return None, None
    qty = stock_count(pid)
    b = InlineKeyboardBuilder()
    if qty > 0:
        btn(b, "Buy now", "card", "success", callback_data=f"buy:{pid}")
    btn(b, "Back", "back", callback_data="shop")
    b.adjust(1)
    text = (
        f"{E('tag')} <b>{esc(p['name'])}</b>\n\n{esc(p['description'])}\n\n"
        f"{E('money')} Price: ₹{p['price']:g}\n{E('orders')} In stock: {qty}"
    )
    return text, b.as_markup()


@router.message(CommandStart())
async def start(m: Message, state: FSMContext, command: CommandObject):
    await state.clear()
    arg = (command.args or "").strip()
    if arg.startswith("p") and arg[1:].isdigit():  # deep link from channel post
        text, kb = product_view(int(arg[1:]))
        if text:
            return await m.answer(text, reply_markup=kb)
    await m.answer(
        f"{E('wave')} Welcome {esc(m.from_user.first_name)}!\n\n"
        "Browse products, pay via UPI, and get your item delivered here.",
        reply_markup=main_menu(),
    )


@router.message(Command("myid"))
async def myid(m: Message):
    role = "ADMIN ✅" if is_admin(m.from_user.id) else "not an admin"
    await m.answer(f"Your Telegram ID: <code>{m.from_user.id}</code>\nStatus: {role}")


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Cancelled.", reply_markup=main_menu())


@router.callback_query(F.data == "verify")
async def verify(cb: CallbackQuery):
    if await is_joined(cb.bot, cb.from_user.id):
        await show(cb, f"{E('ok')} Verified! Welcome.", main_menu())
        await cb.answer()
    else:
        await cb.answer("You haven't joined the channel yet.", show_alert=True)


@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "Main menu:", main_menu())
    await cb.answer()


@router.callback_query(F.data == "support")
async def support(cb: CallbackQuery):
    await show(cb, f"{E('help')} Need help? Contact {esc(SUPPORT_USERNAME)}", back_kb())
    await cb.answer()


@router.callback_query(F.data == "shop")
async def shop(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = db.execute("SELECT id, name, price FROM products").fetchall()
    if not rows:
        await show(cb, "No products available yet.", back_kb())
        return await cb.answer()
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=f"{r['name']} - ₹{r['price']:g} ({stock_count(r['id'])} left)", callback_data=f"prod:{r['id']}")
    btn(b, "Back", "back", callback_data="menu")
    b.adjust(1)
    await show(cb, f"{E('shop')} Choose a product:", b.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("prod:"))
async def product(cb: CallbackQuery):
    text, kb = product_view(int(cb.data.split(":")[1]))
    if not text:
        return await cb.answer("Product not found", show_alert=True)
    await show(cb, text, kb)
    await cb.answer()


@router.callback_query(F.data.startswith("buy:"))
async def buy(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p or stock_count(pid) == 0:
        return await cb.answer("Out of stock!", show_alert=True)
    await state.clear()
    b = InlineKeyboardBuilder()
    btn(b, "I have paid", "ok", "success", callback_data=f"paid:{pid}")
    btn(b, "Cancel", "no", "danger", callback_data="shop")
    b.adjust(1)
    text = (
        f"{E('card')} <b>Payment for: {esc(p['name'])}</b>\n\n"
        f"Pay EXACTLY <b>₹{p['price']:g}</b> to this UPI ID:\n<code>{esc(get_setting('upi', UPI_ID))}</code>\n\n"
        f"{E('warn')} Pay the exact amount. After paying, tap “I have paid”, then send your "
        "payment screenshot and the 12-digit UTR / UPI Ref number."
    )
    qr = get_setting("qr_file_id")
    try:
        await cb.message.delete()
    except Exception:
        pass
    if qr:
        try:
            await cb.message.answer_photo(qr, caption=text, reply_markup=b.as_markup())
        except Exception:
            await cb.message.answer(text, reply_markup=b.as_markup())
    else:
        await cb.message.answer(text, reply_markup=b.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("paid:"))
async def paid(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
    if stock_count(pid) == 0:
        return await cb.answer("Sorry, this product just went out of stock.", show_alert=True)
    await state.set_state(Pay.proof)
    await state.update_data(pid=pid)
    await cb.message.answer(f"{E('camera')} Send your payment screenshot now.\n\n/cancel to stop.")
    await cb.answer()


@router.message(Pay.proof, F.photo)
async def got_proof(m: Message, state: FSMContext):
    await state.update_data(proof=m.photo[-1].file_id)
    await state.set_state(Pay.utr)
    await m.answer(f"{E('ok')} Screenshot received.\n\nNow send the 12-digit UTR / UPI Ref number from the payment.")


@router.message(Pay.proof)
async def need_photo(m: Message):
    await m.answer("Please send the payment screenshot as a photo, or /cancel.")


@router.message(Pay.utr, F.text)
async def got_utr(m: Message, state: FSMContext):
    utr = m.text.strip()
    if not re.fullmatch(r"\d{12}", utr):
        return await m.answer("UTR must be exactly 12 digits. Please check and send again, or /cancel.")
    if db.execute("SELECT 1 FROM orders WHERE utr=?", (utr,)).fetchone():
        return await m.answer("❌ This UTR was already used. Send the correct one, or contact support.")

    data = await state.get_data()
    p = db.execute("SELECT * FROM products WHERE id=?", (data["pid"],)).fetchone()
    item = db.execute(
        "SELECT id FROM stock WHERE product_id=? AND status='available' LIMIT 1", (data["pid"],)
    ).fetchone()
    if not p or not item:
        await state.clear()
        return await m.answer(f"Sorry, this product went out of stock. Contact {esc(SUPPORT_USERNAME)} for help.")

    # reserve the item so two buyers can't get the same one
    db.execute("UPDATE stock SET status='reserved' WHERE id=?", (item["id"],))
    cur = db.execute(
        """INSERT INTO orders(user_id, username, product_id, product_name, price, stock_id, utr, proof, created)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (m.from_user.id, m.from_user.username, p["id"], p["name"], p["price"], item["id"], utr, data["proof"], now()),
    )
    db.commit()
    await state.clear()
    await send_to_admins(m.bot, cur.lastrowid)
    await m.answer(
        f"{E('wait')} Payment submitted! Order #{cur.lastrowid}\n\nAn admin will verify it shortly. "
        "You'll receive your product here once approved.",
        reply_markup=main_menu(),
    )


@router.message(Pay.utr)
async def need_utr(m: Message):
    await m.answer("Please send the 12-digit UTR as text, or /cancel.")


@router.callback_query(F.data == "orders")
async def orders(cb: CallbackQuery):
    rows = db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10", (cb.from_user.id,)).fetchall()
    status_text = {
        "pending": f"{E('wait')} Pending",
        "approved": f"{E('ok')} Completed",
        "rejected": f"{E('no')} Rejected",
    }
    if not rows:
        text = "You have no orders yet."
    else:
        parts = []
        for r in rows:
            line = f"#{r['id']} • {esc(r['product_name'])} • ₹{r['price']:g} • {status_text.get(r['status'], r['status'])}"
            if r["status"] == "approved":
                line += f"\n{E('key')} <code>{esc(r['content'])}</code>"
            parts.append(line)
        text = f"{E('orders')} Your orders:\n\n" + "\n\n".join(parts)
    await show(cb, text[:4000], back_kb())
    await cb.answer()


# ---------------------------------- ADMIN APPROVAL --------------------------------
def order_caption(o):
    return (
        f"🧾 Order #{o['id']}\n"
        f"User: {o['user_id']} (@{esc(o['username'])})\n"
        f"Product: {esc(o['product_name'])}\n"
        f"Amount: ₹{o['price']:g}\n"
        f"UTR: <code>{esc(o['utr'])}</code>\n"
        f"Time: {o['created']}"
    )


def decision_kb(oid):
    b = InlineKeyboardBuilder()
    btn(b, "Approve", "ok", "success", callback_data=f"oa:{oid}")
    btn(b, "Reject", "no", "danger", callback_data=f"or:{oid}")
    return b.as_markup()


async def send_to_admins(bot: Bot, oid: int):
    o = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    for aid in ADMIN_IDS:
        try:
            await bot.send_photo(aid, o["proof"], caption=order_caption(o), reply_markup=decision_kb(oid))
        except Exception as e:
            logging.warning("Could not notify admin %s: %s", aid, e)


@router.callback_query(F.data.startswith(("oa:", "or:")))
async def order_decision(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Not allowed", show_alert=True)
    action, oid = cb.data.split(":")
    o = db.execute("SELECT * FROM orders WHERE id=?", (int(oid),)).fetchone()
    if not o or o["status"] != "pending":
        return await cb.answer("Already processed", show_alert=True)

    if action == "oa":
        item = db.execute("SELECT content FROM stock WHERE id=?", (o["stock_id"],)).fetchone()
        db.execute("UPDATE stock SET status='sold' WHERE id=?", (o["stock_id"],))
        db.execute("UPDATE orders SET status='approved', content=? WHERE id=?", (item["content"], o["id"]))
        db.commit()
        msg = (
            f"{E('ok')} <b>Transaction complete!</b>\n\n"
            f"Order #{o['id']}\n{E('tag')} {esc(o['product_name'])}\n{E('money')} ₹{o['price']:g}\n\n"
            f"{E('key')} Your product:\n<code>{esc(item['content'])}</code>\n\n"
            f"Thank you for your purchase! {E('party')}"
        )
        label = "APPROVED ✅"
    else:
        db.execute("UPDATE stock SET status='available' WHERE id=?", (o["stock_id"],))
        db.execute("UPDATE orders SET status='rejected' WHERE id=?", (o["id"],))
        db.commit()
        msg = (
            f"{E('no')} Your payment for order #{o['id']} ({esc(o['product_name'])}) could not be verified.\n"
            f"If you think this is a mistake, contact {esc(SUPPORT_USERNAME)} with your UTR."
        )
        label = "REJECTED ❌"

    try:
        await cb.message.edit_caption(
            caption=f"{esc(cb.message.caption)}\n\n<b>{label}</b> by {esc(cb.from_user.first_name)}"
        )
    except Exception:
        pass
    try:
        await cb.bot.send_message(o["user_id"], msg)
    except Exception:
        await cb.message.answer("⚠️ Could not message the user (they may have blocked the bot).")
    await cb.answer("Done")


# ------------------------------------ ADMIN COMMANDS ------------------------------
def admin_only(m: Message):
    return is_admin(m.from_user.id)


@router.message(Command("admin"))
async def admin_help(m: Message):
    if not admin_only(m):
        return
    await m.answer(
        "🛠 <b>ADMIN PANEL</b>\n\n"
        "<b>Products</b>\n"
        "/addproduct Name | price | description\n"
        "/editname id | new name\n"
        "/editprice id | new price\n"
        "/editdesc id | new description\n"
        "/delproduct id\n"
        "/products\n"
        "/announce id (post the product in your channel)\n\n"
        "<b>Stock</b> (one item per line)\n"
        "/addstock id\nitem1\nitem2\n\n"
        "<b>Orders</b>\n"
        "/pending (resend pending orders)\n"
        "/stats\n\n"
        "<b>Settings</b>\n"
        "/setupi upi@bank\n"
        "Send a photo with caption /setqr to set the payment QR\n"
        "/setchannel -1001234567890 (or @channel, or off)\n"
        "/setchannellink https://t.me/+abc\n"
        "/checkchannel (tests the force-join setup)\n\n"
        "<b>Premium emojis</b>\n"
        "/emojis (list slots)\n"
        "/setemoji slot 🔥 (use a premium emoji)\n"
        "/delemoji slot (or all)\n"
        "/fancybuttons on|off (coloured buttons + icons)\n\n"
        "<b>Users</b>\n"
        "/broadcast message\n"
        "/ban user_id   /unban user_id"
    )


def split_args(args, n):
    parts = [x.strip() for x in (args or "").split("|", n - 1)]
    if len(parts) != n or not all(parts):
        raise ValueError
    return parts


@router.message(Command("addproduct"))
async def addproduct(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        name, price, *rest = [x.strip() for x in command.args.split("|")]
        price = float(price)
    except Exception:
        return await m.answer("Usage: /addproduct Name | price | description")
    cur = db.execute(
        "INSERT INTO products(name, price, description) VALUES(?,?,?)", (name, price, rest[0] if rest else "")
    )
    db.commit()
    await m.answer(f"✅ Product added, ID {cur.lastrowid}.\nAdd stock: /addstock {cur.lastrowid}")


@router.message(Command("editname"))
async def editname(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        pid, val = split_args(command.args, 2)
        db.execute("UPDATE products SET name=? WHERE id=?", (val, int(pid)))
        db.commit()
        await m.answer("✅ Name updated.")
    except Exception:
        await m.answer("Usage: /editname id | new name")


@router.message(Command("editprice"))
async def editprice(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        pid, val = split_args(command.args, 2)
        db.execute("UPDATE products SET price=? WHERE id=?", (float(val), int(pid)))
        db.commit()
        await m.answer("✅ Price updated.")
    except Exception:
        await m.answer("Usage: /editprice id | new price")


@router.message(Command("editdesc"))
async def editdesc(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        pid, val = split_args(command.args, 2)
        db.execute("UPDATE products SET description=? WHERE id=?", (val, int(pid)))
        db.commit()
        await m.answer("✅ Description updated.")
    except Exception:
        await m.answer("Usage: /editdesc id | new description")


@router.message(Command("delproduct"))
async def delproduct(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        pid = int(command.args)
    except Exception:
        return await m.answer("Usage: /delproduct id")
    db.execute("DELETE FROM products WHERE id=?", (pid,))
    db.execute("DELETE FROM stock WHERE product_id=? AND status='available'", (pid,))
    db.commit()
    await m.answer("🗑 Product deleted (unsold stock removed).")


@router.message(Command("products"))
async def products_list(m: Message):
    if not admin_only(m):
        return
    rows = db.execute("SELECT id, name, price FROM products").fetchall()
    await m.answer(
        "\n".join(f"{r['id']}. {esc(r['name'])} - ₹{r['price']:g} - stock {stock_count(r['id'])}" for r in rows)
        or "No products."
    )


@router.message(Command("addstock"))
async def addstock(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    if not command.args:
        return await m.answer("Usage:\n/addstock 1\nitem1\nitem2")
    lines = command.args.split("\n")
    try:
        pid = int(lines[0].strip())
    except ValueError:
        return await m.answer("First line must be the product ID.")
    if not db.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
        return await m.answer("Product ID not found.")
    items = [x.strip() for x in lines[1:] if x.strip()]
    if not items:
        return await m.answer("Add items one per line after the ID.")
    db.executemany("INSERT INTO stock(product_id, content) VALUES(?,?)", [(pid, i) for i in items])
    db.commit()
    await m.answer(f"✅ Added {len(items)} item(s). Stock now: {stock_count(pid)}")


@router.message(Command("pending"))
async def pending(m: Message):
    if not admin_only(m):
        return
    rows = db.execute("SELECT * FROM orders WHERE status='pending'").fetchall()
    if not rows:
        return await m.answer("No pending orders 🎉")
    for o in rows:
        await m.answer_photo(o["proof"], caption=order_caption(o), reply_markup=decision_kb(o["id"]))


@router.message(Command("stats"))
async def stats(m: Message):
    if not admin_only(m):
        return
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    today = datetime.now().strftime("%Y-%m-%d") + "%"
    await m.answer(
        "📊 <b>Stats</b>\n\n"
        f"Users: {q('SELECT COUNT(*) FROM users')}\n"
        f"Completed orders: {q('SELECT COUNT(*) FROM orders WHERE status=?', 'approved')}\n"
        f"Pending orders: {q('SELECT COUNT(*) FROM orders WHERE status=?', 'pending')}\n"
        f"Total revenue: ₹{q('SELECT COALESCE(SUM(price),0) FROM orders WHERE status=?', 'approved'):g}\n"
        f"Today's revenue: ₹{q('SELECT COALESCE(SUM(price),0) FROM orders WHERE status=? AND created LIKE ?', 'approved', today):g}"
    )


@router.message(Command("setupi"))
async def setupi(m: Message, command: CommandObject):
    if not admin_only(m) or not command.args:
        return
    set_setting("upi", command.args.strip())
    await m.answer(f"✅ UPI ID set to <code>{esc(command.args.strip())}</code>")


@router.message(F.photo, F.caption.startswith("/setqr"))
async def setqr(m: Message):
    if not admin_only(m):
        return
    set_setting("qr_file_id", m.photo[-1].file_id)
    await m.answer("✅ Payment QR updated.")


@router.message(Command("setchannel"))
async def setchannel(m: Message, command: CommandObject):
    if not admin_only(m) or not command.args:
        return await m.answer("Usage: /setchannel -1001234567890   or   /setchannel @channel   or   /setchannel off")
    val = command.args.strip()
    if val.lower() == "off":
        set_setting("channel", "")
        return await m.answer("✅ Force-join turned off.")
    set_setting("channel", norm_channel(val))
    await m.answer(
        f"✅ Force-join channel set to <code>{esc(norm_channel(val))}</code>\n"
        "Make the bot an ADMIN in that channel, then run /checkchannel."
    )


@router.message(Command("setchannellink"))
async def setchannellink(m: Message, command: CommandObject):
    if not admin_only(m) or not command.args:
        return
    set_setting("channel_link", command.args.strip())
    await m.answer("✅ Channel link saved.")


@router.message(Command("checkchannel"))
async def checkchannel(m: Message):
    if not admin_only(m):
        return
    ch = current_channel()
    if not ch:
        return await m.answer("❌ No channel is set. Use /setchannel or the FORCE_CHANNEL variable.")
    ref = channel_ref(ch)
    lines = [f"Channel setting: <code>{esc(ch)}</code>"]
    try:
        chat = await m.bot.get_chat(ref)
        lines.append(f"✅ Channel found: {esc(chat.title)}")
    except Exception as e:
        lines.append(f"❌ Cannot find the channel: {esc(e)}\n   → The ID is wrong, or the bot was never added to the channel.")
        return await m.answer("\n".join(lines))
    try:
        me = await m.bot.me()
        mem = await m.bot.get_chat_member(ref, me.id)
        if mem.status in ("administrator", "creator"):
            lines.append("✅ Bot is an admin in the channel.")
        else:
            lines.append(f"❌ Bot status is “{mem.status}”. Make the bot an ADMIN of the channel.")
    except Exception as e:
        lines.append(f"❌ Cannot read the bot's role: {esc(e)}")
    try:
        mem = await m.bot.get_chat_member(ref, m.from_user.id)
        lines.append(f"✅ Membership check works (your status: {mem.status}).")
    except Exception as e:
        lines.append(f"❌ Membership check failed: {esc(e)}")
    url = await channel_url(m.bot)
    lines.append(f"{'✅' if url else '❌'} Join link: {esc(url) if url else 'none (set /setchannellink https://t.me/+...)'}")
    await m.answer("\n".join(lines))


@router.message(Command("fancybuttons"))
async def fancybuttons(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    arg = (command.args or "").strip().lower()
    if arg not in ("on", "off"):
        return await m.answer(f"Usage: /fancybuttons on|off   (now: {get_setting('fancy_buttons', 'on')})")
    set_setting("fancy_buttons", arg)
    await m.answer(f"✅ Coloured buttons and icons: {arg}")


@router.message(Command("announce"))
async def announce(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        pid = int(command.args)
    except Exception:
        return await m.answer("Usage: /announce product_id")
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return await m.answer("Product not found.")
    ch = current_channel()
    if not ch:
        return await m.answer("No channel set. Use /setchannel first.")
    me = await m.bot.me()
    status = "Available" if stock_count(pid) else "Out of stock"
    text = (
        "🆕 <b>New Service Available</b>\n\n"
        f"🏷 <b>Service:</b> {esc(p['name'])}\n"
        f"📝 <b>Description:</b> {esc(p['description'])}\n"
        f"💰 <b>Pricing:</b> ₹{p['price']:g}\n"
        f"📦 <b>Status:</b> {status}\n\n"
        "📌 <b>Open this service:</b>"
    )
    b = InlineKeyboardBuilder()
    # plain emoji + colour only: Telegram does not allow custom emoji from bots in channels
    b.button(text="🛒 Open Service", url=f"https://t.me/{me.username}?start=p{pid}",
             **({"style": "success"} if fancy() else {}))
    try:
        await m.bot.send_message(channel_ref(ch), text, reply_markup=b.as_markup())
        await m.answer("✅ Posted in the channel.")
    except Exception as e:
        await m.answer(f"❌ Could not post: {esc(e)}\nMake the bot a channel admin with “Post messages” permission.")


# ---- premium emojis ----
@router.message(Command("emojis"))
async def emojis(m: Message):
    if not admin_only(m):
        return
    rows = [f"{'✅' if get_setting('emoji:' + k) else '▫️'} {k}  {v}" for k, v in EMOJI.items()]
    await m.answer(
        "Premium emoji slots (✅ = custom set):\n\n" + "\n".join(rows) +
        "\n\nSet one: /setemoji lock 🔒  (send it using a PREMIUM emoji)\nRemove: /delemoji lock  or  /delemoji all"
    )


@router.message(Command("setemoji"))
async def setemoji(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    slot = (command.args or "").split()[0] if command.args else ""
    ents = [e for e in (m.entities or []) if e.type == "custom_emoji"]
    if slot not in EMOJI or not ents:
        return await m.answer(
            "Usage: /setemoji slot <premium emoji>\nExample: /setemoji ok ✅ (with a premium emoji)\n"
            "Slots: " + ", ".join(EMOJI)
        )
    set_setting(f"emoji:{slot}", ents[0].custom_emoji_id)
    try:
        tb = InlineKeyboardBuilder()
        btn(tb, "Button test", slot, "primary", callback_data="menu")
        await m.answer(
            f"Saved for <b>{slot}</b>: {E(slot)}\nThe button below should show it as its icon:",
            reply_markup=tb.as_markup(),
        )
    except Exception as e:
        del_setting(f"emoji:{slot}")
        await m.answer(
            "❌ Telegram refused this emoji, so I removed it.\n"
            "The bot owner's account must have Telegram Premium.\n" + esc(e)
        )


@router.message(Command("delemoji"))
async def delemoji(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    arg = (command.args or "").strip()
    if arg == "all":
        db.execute("DELETE FROM settings WHERE key LIKE 'emoji:%'")
        db.commit()
        return await m.answer("✅ All premium emojis removed.")
    if arg in EMOJI:
        del_setting(f"emoji:{arg}")
        return await m.answer(f"✅ Removed {arg}.")
    await m.answer("Usage: /delemoji slot  or  /delemoji all")


# ---- users ----
@router.message(Command("ban"))
async def ban(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        db.execute("UPDATE users SET banned=1 WHERE id=?", (int(command.args),))
        db.commit()
        await m.answer("🚫 User banned.")
    except Exception:
        await m.answer("Usage: /ban user_id")


@router.message(Command("unban"))
async def unban(m: Message, command: CommandObject):
    if not admin_only(m):
        return
    try:
        db.execute("UPDATE users SET banned=0 WHERE id=?", (int(command.args),))
        db.commit()
        await m.answer("✅ User unbanned.")
    except Exception:
        await m.answer("Usage: /unban user_id")


@router.message(Command("broadcast"))
async def broadcast(m: Message):
    if not admin_only(m):
        return
    # html_text keeps formatting and premium emojis the admin typed
    text = re.sub(r"^/broadcast(@\w+)?\s*", "", m.html_text or "")
    if not text.strip():
        return await m.answer("Usage: /broadcast your message")
    ids = [r["id"] for r in db.execute("SELECT id FROM users WHERE banned=0").fetchall()]
    ok = 0
    for uid in ids:
        try:
            await m.bot.send_message(uid, text)
            ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)  # stay under Telegram rate limits
    await m.answer(f"📣 Sent to {ok}/{len(ids)} users.")


# ------------------------------------- RUN ----------------------------------------
async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set.")
    logging.info("Admin IDs loaded: %s", ADMIN_IDS)
    if not ADMIN_IDS:
        logging.warning("ADMIN_IDS is empty! Set it in Railway Variables.")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
