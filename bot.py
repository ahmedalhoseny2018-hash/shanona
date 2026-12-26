"""Telegram bot for Pizza Empire v3 (connects pizza_engine.py to Telegram)."""
from __future__ import annotations

import asyncio
import logging
import os
import pickle
import random
import sys
import threading
import time
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from pizza_engine import (
    EXTRAS,
    HOUSES,
    RECIPES,
    ROLE_LIMITS,
    UNIT_PRICE,
    UPGRADES,
    GameError,
    Registry,
    Restaurant,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("pizza_bot")

ROLE_AR = {
    "manager": "مدير",
    "cashier": "كاشير",
    "chef": "شيف",
    "packer": "مغلف",
    "buyer": "مشتريات",
    "driver": "سائق",
}

ITEMS_AR = {
    "dough": "عجين",
    "sauce": "صلصة",
    "cheese": "جبن",
    "olives": "زيتون",
    "pepperoni": "بيبروني",
    "veggies": "خضار",
    "chicken": "دجاج",
    "fries": "بطاطس",
    "soda": "مشروب غازي",
    "ketchup": "كاتشب",
    "box_s": "علبة صغيرة",
    "box_l": "علبة كبيرة",
}

UPGRADES_AR = {
    "oven": ("فرن إضافي", "+1 خانة فرن لكل مستوى"),
    "warmer": ("حافظة بيتزا", "+2 سعة للحافظة لكل مستوى"),
    "stock": ("توسعة المخزن", "+20 سعة لكل مكون لكل مستوى"),
    "insulated": ("صناديق عازلة للحرارة", "+25% وقت قبل برودة وتلف البيتزا"),
    "bike": ("دراجة توصيل سريعة", "توصيل أسرع (9ث بدل 12ث لكل مربع)"),
}

EVENTS_AR = {
    "peak": "🔥 ذروة طلبات (ضعف عدد العملاء)",
    "shortage": "📉 نقص مخزون (ارتفاع السعر ×1.5)",
    "inspector": "🧑‍⚕️ مفتش الصحة (هدر أقل من 5% يرفع التقييم)",
}

RECIPES_AR = {
    "margherita": "مارغريتا",
    "pepperoni": "بيبروني",
    "veggie": "خضار",
    "chicken": "دجاج",
    "quattro": "كواترو",
    "special": "سبيشال",
}


def recipe_ar(key: str) -> str:
    return RECIPES_AR.get(key, key)


def is_own_restaurant(r: Restaurant, uid: int) -> bool:
    if r.owner_id == uid:
        return True
    s = r.staff.get(uid)
    return bool(s and s.status == "active")


def item_ar(key: str) -> str:
    return ITEMS_AR.get(key, key)


def event_text(r: Restaurant) -> str:
    if not r.event:
        return "لا يوجد"
    label = EVENTS_AR.get(r.event, r.event)
    if r.event == "shortage" and r.event_item:
        return f"{label} — {item_ar(r.event_item)}"
    return label


def require_role(r: Restaurant, uid: int, required_role: str) -> None:
    s = r.staff.get(uid)
    req_name = ROLE_AR.get(required_role, required_role)
    if not s or s.status != "active":
        raise GameError(f"يجب أن تنضم لوظيفة «{req_name}» أولاً للقيام بهذه المهمة.")
    if s.role == "manager":
        raise GameError(f"المدير لا يمكنه الشراء أو تنفيذ مهام الموظفين! هذه المهمة خاصة بـ «{req_name}».")
    if s.role != required_role:
        cur_name = ROLE_AR.get(s.role, s.role)
        raise GameError(f"هذه المهمة خاصة بـ «{req_name}» فقط (وظيفتك الحالية: {cur_name}).")

registry = Registry(time.time)
restaurants: dict[int, Restaurant] = {}
known_users_by_username: dict[str, int] = {}
user_labels: dict[int, str] = {}
pending_hire: dict[tuple[int, int], str] = {}

_save_lock = threading.Lock()


def _resolve_data_file() -> Path:
    env_path = os.getenv("DATA_PATH", "").strip()
    if env_path:
        p = Path(env_path)
        if p.is_dir() or env_path.endswith(("/", "\\")) or p.suffix == "":
            return p / "pizza_data.pkl"
        return p
    vol = Path("/data")
    if vol.is_dir() and os.access(vol, os.W_OK):
        return vol / "pizza_data.pkl"
    return Path(__file__).with_name("pizza_data.pkl")


DATA_FILE = _resolve_data_file()
DATABASE_URL = ""


def _resolve_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def _build_payload() -> bytes:
    payload = {
        "bankrupt": dict(registry.bankrupt),
        "restaurants": dict(restaurants),
        "known_users_by_username": dict(known_users_by_username),
        "user_labels": dict(user_labels),
    }
    return pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)


def _apply_payload(raw: bytes) -> None:
    payload = pickle.loads(raw)
    registry.bankrupt.clear()
    registry.bankrupt.update(payload.get("bankrupt", {}))
    restaurants.clear()
    for cid, r in payload.get("restaurants", {}).items():
        r.clock = time.time
        r.registry = registry
        restaurants[cid] = r
    known_users_by_username.clear()
    known_users_by_username.update(payload.get("known_users_by_username", {}))
    user_labels.clear()
    user_labels.update(payload.get("user_labels", {}))


def _ensure_pg_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_state (
                id INTEGER PRIMARY KEY,
                data BYTEA NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )


def save_state() -> None:
    try:
        with _save_lock:
            raw = _build_payload()
            if DATABASE_URL:
                import psycopg
                with psycopg.connect(DATABASE_URL) as conn:
                    _ensure_pg_table(conn)
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO bot_state (id, data, updated_at)
                            VALUES (1, %s, NOW())
                            ON CONFLICT (id) DO UPDATE
                            SET data = EXCLUDED.data, updated_at = NOW()
                            """,
                            (raw,),
                        )
                return
            DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = DATA_FILE.with_suffix(DATA_FILE.suffix + ".tmp")
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, DATA_FILE)
    except Exception:
        logger.exception("Failed to save state")


def load_state() -> None:
    if DATABASE_URL:
        try:
            import psycopg
            with psycopg.connect(DATABASE_URL) as conn:
                _ensure_pg_table(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT data FROM bot_state WHERE id = 1")
                    row = cur.fetchone()
            if not row:
                logger.info("No saved state found in PostgreSQL yet (starting fresh).")
                return
            _apply_payload(bytes(row[0]))
            logger.info(
                "Loaded %d restaurant(s) and %d user(s) from PostgreSQL.",
                len(restaurants), len(user_labels),
            )
        except Exception:
            logger.exception("Failed to load state from PostgreSQL")
        return

    if not DATA_FILE.exists():
        logger.info("No saved state file found at %s (starting fresh).", DATA_FILE)
        return
    try:
        with open(DATA_FILE, "rb") as f:
            _apply_payload(f.read())
        logger.info(
            "Loaded %d restaurant(s) and %d user(s) from %s",
            len(restaurants), len(user_labels), DATA_FILE,
        )
    except Exception:
        logger.exception("Failed to load state from %s", DATA_FILE)


def remember_user(user) -> None:
    if not user:
        return
    if getattr(user, "username", None):
        uname = user.username.lower()
        known_users_by_username[uname] = user.id
        user_labels[user.id] = f"@{user.username}"
    elif getattr(user, "full_name", None):
        user_labels.setdefault(user.id, user.full_name)


def user_label(uid: int) -> str:
    return user_labels.get(uid, str(uid))


def get_restaurant(chat_id: int) -> Restaurant:
    r = restaurants.get(chat_id)
    if not r or r.closed:
        raise GameError("لا يوجد مطعم مفتوح في هذه المحادثة. اكتب /new لإنشاء مطعم.")
    return r


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🧾 الكاشير", callback_data="view:cashier"),
            InlineKeyboardButton("👨‍🍳 المطبخ", callback_data="view:kitchen"),
        ],
        [
            InlineKeyboardButton("📦 التغليف", callback_data="view:pack"),
            InlineKeyboardButton("🛵 التوصيل", callback_data="view:deliver"),
        ],
        [
            InlineKeyboardButton("🛒 المشتريات", callback_data="view:buy"),
            InlineKeyboardButton("⚙️ الإدارة", callback_data="view:manage"),
        ],
        [
            InlineKeyboardButton("📊 الحالة والمخزون", callback_data="view:status"),
            InlineKeyboardButton("👥 الوظائف", callback_data="view:roles"),
        ],
        [
            InlineKeyboardButton("🏆 أفضل المطاعم", callback_data="view:top"),
            InlineKeyboardButton("🥇 ترتيب الموظفين", callback_data="view:rank"),
        ],
        [
            InlineKeyboardButton("🍕 اطلب من مطعم آخر", callback_data="view:order"),
        ],
    ])


def back_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton("🔙 القائمة الرئيسية", callback_data="view:home")]


def status_text(r: Restaurant) -> str:
    staff_lines = [
        f"• {ROLE_AR.get(s.role, s.role)} (`{user_label(uid)}`)"
        for uid, s in r.staff.items()
        if s.status == "active"
    ]
    return (
        f"🍕 *{r.name}*\n"
        f"⭐ التقييم: `{r.stars:.2f}` | 💰 الخزينة: `{r.treasury:.0f}`\n"
        f"📅 اليوم: `{r.days_open + 1}` | 🔥 السلسلة: `{r.streak}`\n"
        f"🎲 حدث اليوم: {event_text(r)}\n"
        f"👥 الطاقم ({len(staff_lines)}): " + (", ".join(staff_lines) if staff_lines else "لا يوجد")
    )


async def send_or_edit(update: Update, text: str, reply_markup: InlineKeyboardMarkup | None = None):
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, reply_markup=reply_markup, parse_mode="Markdown"
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    elif update.message:
        await update.message.reply_text(
            text, reply_markup=reply_markup, parse_mode="Markdown"
        )


# ------------------------------------------------------------------- Commands
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    chat_id = update.effective_chat.id
    if chat_id in restaurants and not restaurants[chat_id].closed:
        await send_or_edit(update, status_text(restaurants[chat_id]), main_keyboard())
        return
    await update.message.reply_text(
        "🍕 *أهلاً بك في بوت إمبراطورية البيتزا!*\n\n"
        "الأوامر المتاحة:\n"
        "• `/new اسم_المطعم` — فتح مطعم جديد\n"
        "• `/join الوظيفة` — الانضمام لوظيفة (`manager`, `cashier`, `chef`, `packer`, `buyer`, `driver`)\n"
        "• `/menu` — عرض لوحة التحكم\n"
        "• `/status` — عرض حالة المطعم\n"
        "• `/top` — ترتيب أفضل المطاعم\n"
        "• `/rank` — ترتيب الموظفين في المطعم\n"
        "• `/order` — طلب بيتزا من مطعم لاعب آخر\n"
        "• `/cancel` — إلغاء العملية الحالية",
        parse_mode="Markdown",
    )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    chat_id = update.effective_chat.id
    uid = update.effective_user.id
    if chat_id in restaurants and not restaurants[chat_id].closed:
        await update.message.reply_text("⚠️ يوجد مطعم مفتوح بالفعل! استخدم /menu للتحكم.")
        return
    try:
        registry.can_create(uid)
    except GameError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    name = " ".join(context.args).strip() or f"بيتزا {update.effective_user.first_name}"
    r = Restaurant(name, time.time, owner_id=uid, registry=registry)
    r.hire(uid, "manager")
    r.roll_daily_event()
    restaurants[chat_id] = r
    save_state()
    await update.message.reply_text(
        f"✅ تم افتتاح مطعم *{r.name}* وتعيينك مديراً!\n"
        "اختر وظيفة أخرى (مثل كاشير) أو ابدأ من اللوحة:",
        reply_markup=main_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    try:
        r = get_restaurant(update.effective_chat.id)
        if not context.args:
            roles = ", ".join(ROLE_LIMITS.keys())
            await update.message.reply_text(f"استخدم: `/join <role>`\nالوظائف: `{roles}`", parse_mode="Markdown")
            return
        role = context.args[0].lower()
        r.hire(update.effective_user.id, role)
        save_state()
        await update.message.reply_text(f"✅ تم تعيينك بوظيفة: *{ROLE_AR.get(role, role)}*", parse_mode="Markdown")
    except GameError as e:
        await update.message.reply_text(f"⚠️ {e}")


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    try:
        r = get_restaurant(update.effective_chat.id)
        await send_or_edit(update, status_text(r), main_keyboard())
    except GameError as e:
        await update.message.reply_text(f"⚠️ {e}")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    key = (update.effective_chat.id, update.effective_user.id)
    if pending_hire.pop(key, None):
        await update.message.reply_text("✅ تم إلغاء عملية التوظيف.")
    else:
        await update.message.reply_text("لا توجد عملية حالية لإلغائها.")


def build_top_restaurants_text() -> str:
    active = [r for r in restaurants.values() if not r.closed]
    if not active:
        return "🏆 *ترتيب أفضل المطاعم*\n\nلا توجد مطاعم مفتوحة حالياً."
    active.sort(key=lambda r: (r.stars, r.treasury, r.streak), reverse=True)
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 *ترتيب أفضل المطاعم*\n"]
    for i, r in enumerate(active[:10]):
        rank = medals[i] if i < 3 else f"{i + 1}."
        lines.append(
            f"{rank} *{r.name}* — ⭐ `{r.stars:.2f}` | 💰 `{r.treasury:.0f}` | 🔥 `{r.streak}`"
        )
    return "\n".join(lines)


def build_staff_rank_text(r: Restaurant) -> str:
    report = r.player_report()
    if not report:
        return f"🥇 *ترتيب الموظفين — {r.name}*\n\nلا توجد إحصائيات مسجلة بعد."
    rows = []
    for uid, st in report.items():
        delivered = sum(v for k, v in st.items() if k.startswith("delivered_"))
        orders = st.get("orders", 0)
        baked = st.get("baked", 0)
        packed = st.get("packed", 0)
        bought = st.get("bought_value", 0)
        waste = st.get("waste_value", 0)
        score = orders + baked + packed + delivered
        rows.append((score, -waste, uid, orders, baked, packed, delivered, bought, waste))
    rows.sort(reverse=True)
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"🥇 *ترتيب الموظفين — {r.name}*\n"]
    for i, (score, _nw, uid, orders, baked, packed, delivered, bought, waste) in enumerate(rows[:15]):
        rank = medals[i] if i < 3 else f"{i + 1}."
        s = r.staff.get(uid)
        role_txt = f" ({ROLE_AR.get(s.role, s.role)})" if s else ""
        lines.append(
            f"{rank} *{user_label(uid)}*{role_txt} — نقاط: `{score}`\n"
            f"   🧾 `{orders}` | 👨‍🍳 `{baked}` | 📦 `{packed}` | 🛵 `{delivered}` | 🛒 `{bought:.0f}` | 🗑️ `{waste:.0f}`"
        )
    return "\n".join(lines)


def build_order_restaurants_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    others = [
        (cid, r) for cid, r in restaurants.items()
        if not r.closed and not is_own_restaurant(r, uid)
    ]
    buttons = []
    if not others:
        text = (
            "🍕 *اطلب من مطعم آخر*\n\n"
            "لا توجد مطاعم أخرى مفتوحة للطلب حالياً.\n"
            "(لا يمكنك الطلب من مطعمك الخاص أو مطعم تعمل فيه.)"
        )
    else:
        lines = ["🍕 *اختر مطعماً للطلب منه:*\n"]
        for cid, r in sorted(others, key=lambda x: x[1].stars, reverse=True)[:10]:
            lines.append(f"• *{r.name}* — ⭐ `{r.stars:.2f}`")
            buttons.append([
                InlineKeyboardButton(f"🍕 {r.name} (⭐ {r.stars:.1f})", callback_data=f"ord:rest:{cid}")
            ])
        text = "\n".join(lines)
    if any(not r.closed for r in restaurants.values()):
        buttons.append(back_row())
    return text, InlineKeyboardMarkup(buttons)


def build_order_menu_view(target_chat_id: int, target_r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = [
        f"🍕 *قائمة {target_r.name}* (⭐ `{target_r.stars:.2f}`)\n",
        "اختر نوع البيتزا التي تريد طلبها:",
    ]
    buttons = []
    for kind in target_r.menu():
        price = RECIPES[kind]["price"]
        buttons.append([
            InlineKeyboardButton(f"🍕 {recipe_ar(kind)} — {price}", callback_data=f"ord:kind:{target_chat_id}:{kind}")
        ])
    buttons.append([InlineKeyboardButton("🔙 رجوع للمطاعم", callback_data="view:order")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    await update.message.reply_text(build_top_restaurants_text(), parse_mode="Markdown")


async def cmd_rank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    try:
        r = get_restaurant(update.effective_chat.id)
        await update.message.reply_text(build_staff_rank_text(r), parse_mode="Markdown")
    except GameError as e:
        await update.message.reply_text(f"⚠️ {e}")


async def cmd_order(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_user)
    txt, kb = build_order_restaurants_view(update.effective_user.id)
    await update.message.reply_text(txt, reply_markup=kb, parse_mode="Markdown")


# -------------------------------------------------------------- View Builders
def build_cashier_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    waiting = r.waiting_customers()
    buttons = []
    lines = ["🧾 *قسم الكاشير*\n"]
    if not waiting:
        lines.append("لا يوجد عملاء بالانتظار حالياً.")
    else:
        for c in waiting[:8]:
            mood = {"calm": "😊", "tense": "😐", "angry": "😠"}[c.mood(r.clock())]
            vip = "👑 " if c.vip else ""
            ext = f" + {', '.join(c.wanted_extras)}" if c.wanted_extras else ""
            lines.append(f"• #{c.id} {vip}{mood} يطلب *{c.wanted_kind}*{ext} (منزل {c.house})")
            buttons.append([
                InlineKeyboardButton(f"✅ تأكيد طلب #{c.id} ({c.wanted_kind})", callback_data=f"act:confirm:{c.id}")
            ])
    buttons.append([InlineKeyboardButton("🔔 استقبال عملاء جدد", callback_data="act:spawn")])
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_kitchen_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    now = r.clock()
    buttons = []
    lines = [f"👨‍🍳 *المطبخ* (الأفران: {len(r.ovens)}/{r.oven_slots} | الحافظة: {len(r.warmer)}/{r.warmer_cap})\n"]

    # 1. Orders in queue without pizza
    for o, urgent in r.queue_view()[:5]:
        flag = "🔥 عاجل! " if urgent else ""
        lines.append(f"• {flag}طلب #{o.id}: *{o.kind}*")
        buttons.append([InlineKeyboardButton(f"🍕 بدء تحضير #{o.id}", callback_data=f"act:start_pizza:{o.id}")])

    # 2. Pizzas currently assembling
    assembling = [o.pizza for o in r.orders.values() if o.pizza and o.pizza.state == "assembling"]
    for p in assembling[:5]:
        need = RECIPES[p.kind]["steps"]
        done = p.layers
        lines.append(f"• تحضير #{p.order_id} ({p.kind}): `{len(done)}/{len(need)}` مكونات")
        if len(done) < len(need):
            nxt = need[len(done)]
            buttons.append([
                InlineKeyboardButton(f"➕ إضافة {item_ar(nxt)} (#{p.order_id})", callback_data=f"act:layer:{p.order_id}:{nxt}")
            ])
        else:
            buttons.append([
                InlineKeyboardButton(f"🔥 إدخال للفرن (#{p.order_id})", callback_data=f"act:oven:{p.order_id}")
            ])

    # 3. Pizzas in oven
    for p in r.ovens:
        elapsed = int(now - p.oven_in)
        bake = RECIPES[p.kind]["bake"]
        ready = "✅ جاهزة!" if elapsed >= bake else f"⏳ {elapsed}/{bake}ث"
        lines.append(f"• في الفرن #{p.order_id or 'مسبق'} ({p.kind}): {ready}")
        if p.order_id is not None:
            buttons.append([
                InlineKeyboardButton(f"📤 إخراج من الفرن (#{p.order_id})", callback_data=f"act:takeout:{p.order_id}")
            ])

    if len(buttons) == 0:
        lines.append("المطبخ فارغ حالياً.")
    buttons.append([InlineKeyboardButton("🔄 تحديث", callback_data="view:kitchen")])
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_pack_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["📦 *قسم التغليف*\n"]
    buttons = []
    ready_to_pack = [
        o for o in r.orders.values()
        if o.status == "confirmed" and o.pizza and o.pizza.state == "baked"
    ]
    if not ready_to_pack:
        lines.append("لا توجد بيتزا مخبوزة بانتظار التغليف.")
    for o in ready_to_pack[:6]:
        ext_names = "، ".join(item_ar(e) for e in o.extras)
        ext = f" | إضافات: {ext_names} ({'جاهزة' if o.extras_ready else 'ناقصة'})" if o.extras else ""
        lines.append(f"• طلب #{o.id} ({o.kind}){ext}")
        row = []
        if o.extras and not o.extras_ready:
            row.append(InlineKeyboardButton(f"🍟 تجهيز إضافات #{o.id}", callback_data=f"act:extras:{o.id}"))
        box = "large" if o.extras else "small"
        box_ar = "كبيرة" if box == "large" else "صغيرة"
        row.append(InlineKeyboardButton(f"📦 تغليف ({box_ar}) #{o.id}", callback_data=f"act:pack:{o.id}:{box}"))
        buttons.append(row)
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_deliver_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["🛵 *قسم التوصيل*\n"]
    buttons = []
    ready = [o for o in r.orders.values() if o.status == "ready"]
    if not ready:
        lines.append("لا توجد طلبات جاهزة للتوصيل.")
    for o in ready[:6]:
        lines.append(f"• طلب #{o.id} ({o.kind}) ⬅️ منزل `{o.house}`")
        buttons.append([
            InlineKeyboardButton(f"🛵 توصيل #{o.id} لمنزل {o.house}", callback_data=f"act:deliver:{o.id}:{o.house}")
        ])
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_buy_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"🛒 *المشتريات* (الخزينة: `{r.treasury:.0f}`)\n"]
    buttons = []
    row = []
    for item in UNIT_PRICE:
        price = r.purchase_price(item)
        cap = r.capacity(item)
        ar_name = item_ar(item)
        lines.append(f"• *{ar_name}*: {r.stock[item]}/{cap} (السعر: {price:.0f})")
        row.append(InlineKeyboardButton(f"+10 {ar_name}", callback_data=f"act:buy:{item}:10"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_manage_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = [
        f"⚙️ *الإدارة*\n"
        f"💰 الخزينة: `{r.treasury:.0f}` | 🏦 القرض: `{r.loan_debt:.0f}`\n"
        f"🏠 الإيجار اليومي: `{r.rent():.0f}` | 🔧 الصيانة: `{r.upkeep():.0f}`\n",
        "📈 *الترقيات المتاحة:*",
    ]
    buttons = []
    for u, info in UPGRADES.items():
        name_ar, benefit = UPGRADES_AR.get(u, (u, ""))
        lvl = r.lvl[u]
        max_lvl = info["max"]
        lines.append(
            f"• *{name_ar}* (`{lvl}/{max_lvl}`) — السعر: `{info['cost']}` | صيانة: `+{info['upkeep']}/يوم`\n"
            f"  _{benefit}_"
        )
        if lvl >= max_lvl:
            btn_text = f"✅ {name_ar} (مكتمل {lvl}/{max_lvl})"
        else:
            btn_text = f"⬆️ {name_ar} ({info['cost']})"
        buttons.append([InlineKeyboardButton(btn_text, callback_data=f"act:upgrade:{u}")])
    buttons.append([InlineKeyboardButton("🏦 طلب قرض إنقاذ", callback_data="act:loan")])
    buttons.append([InlineKeyboardButton("🌙 إنهاء اليوم وتسوية الحسابات", callback_data="act:settle")])
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def build_roles_view(r: Restaurant) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["👥 *اختر وظيفتك في المطعم*\n"]
    buttons = []
    for role, limit in ROLE_LIMITS.items():
        cnt = sum(1 for s in r.staff.values() if s.role == role and s.status == "active")
        buttons.append([
            InlineKeyboardButton(f"{ROLE_AR[role]} ({cnt}/{limit})", callback_data=f"act:join:{role}")
        ])
    buttons.append(back_row())
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# ----------------------------------------------------------- Callback Handler
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    answered = False

    async def answer(text: str | None = None, show_alert: bool = False):
        nonlocal answered
        if not answered:
            answered = True
            await query.answer(text, show_alert=show_alert)

    chat_id = update.effective_chat.id
    uid = update.effective_user.id
    remember_user(update.effective_user)
    data = query.data or ""

    try:
        parts = data.split(":")
        kind = parts[0]

        if kind == "view" and parts[1] == "top":
            pending_hire.pop((chat_id, uid), None)
            kb = InlineKeyboardMarkup([back_row()]) if chat_id in restaurants and not restaurants[chat_id].closed else None
            await send_or_edit(update, build_top_restaurants_text(), kb)
            return

        if kind == "view" and parts[1] == "order":
            pending_hire.pop((chat_id, uid), None)
            txt, kb = build_order_restaurants_view(uid)
            await send_or_edit(update, txt, kb)
            return

        if kind == "ord":
            sub = parts[1]
            target_chat_id = int(parts[2])
            target_r = restaurants.get(target_chat_id)
            if not target_r or target_r.closed:
                raise GameError("هذا المطعم لم يعد متاحاً أو تم إغلاقه.")
            if is_own_restaurant(target_r, uid):
                raise GameError("لا يمكنك الطلب من مطعمك الخاص أو مطعم تعمل فيه!")
            if sub == "rest":
                txt, kb = build_order_menu_view(target_chat_id, target_r)
                await send_or_edit(update, txt, kb)
                return
            if sub == "kind":
                pizza_kind = parts[3]
                if pizza_kind not in target_r.menu():
                    raise GameError("هذا النوع غير متاح حالياً في قائمة هذا المطعم.")
                with target_r.lock:
                    target_r._cid += 1
                    cid = target_r._cid
                    house = random.choice(list(HOUSES))
                    target_r.spawn_customer(
                        cid, pizza_kind, extras=[], house=house,
                        patience=300, external_uid=uid,
                    )
                buyer = user_label(uid)
                save_state()
                await answer("✅ تم إرسال طلبك بنجاح!", show_alert=True)
                await send_or_edit(
                    update,
                    f"✅ *تم إرسال طلبك إلى مطعم {target_r.name}!*\n\n"
                    f"• رقم الطلب: `#{cid}`\n"
                    f"• الصنف: *{recipe_ar(pizza_kind)}*\n"
                    f"• المنزل: `{house}`\n\n"
                    "انتظر الكاشير والمطبخ في المطعم لتأكيد وتحضير طلبك.",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع للمطاعم", callback_data="view:order")]]),
                )
                try:
                    await context.bot.send_message(
                        chat_id=target_chat_id,
                        text=(
                            f"🔔 *طلب جديد من لاعب!*\n"
                            f"العميل: `{buyer}` | رقم الطلب: `#{cid}`\n"
                            f"الصنف: *{recipe_ar(pizza_kind)}* (منزل `{house}`)\n"
                            "توجه إلى قسم الكاشير لتأكيد الطلب."
                        ),
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

        r = get_restaurant(chat_id)

        if kind == "view":
            pending_hire.pop((chat_id, uid), None)
            view = parts[1]
            if view == "home":
                await send_or_edit(update, status_text(r), main_keyboard())
            elif view == "rank":
                await send_or_edit(update, build_staff_rank_text(r), InlineKeyboardMarkup([back_row()]))
            elif view == "status":
                stock_txt = "\n".join(f"• {item_ar(k)}: `{v}/{r.capacity(k)}`" for k, v in r.stock.items())
                await send_or_edit(update, f"{status_text(r)}\n\n📦 *المخزون:*\n{stock_txt}", main_keyboard())
            elif view == "cashier":
                txt, kb = build_cashier_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "kitchen":
                txt, kb = build_kitchen_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "pack":
                txt, kb = build_pack_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "deliver":
                txt, kb = build_deliver_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "buy":
                txt, kb = build_buy_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "manage":
                txt, kb = build_manage_view(r)
                await send_or_edit(update, txt, kb)
            elif view == "roles":
                txt, kb = build_roles_view(r)
                await send_or_edit(update, txt, kb)
            return

        if kind == "act":
            act = parts[1]
            if act == "spawn":
                require_role(r, uid, "cashier")
                r.spawn_random_customer()
                txt, kb = build_cashier_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "confirm":
                require_role(r, uid, "cashier")
                cid = int(parts[2])
                c = r.customers[cid]
                r.confirm_order(cid, c.wanted_kind, c.wanted_extras, by=uid)
                txt, kb = build_cashier_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "start_pizza":
                require_role(r, uid, "chef")
                oid = int(parts[2])
                r.start_pizza(oid)
                txt, kb = build_kitchen_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "layer":
                require_role(r, uid, "chef")
                oid, ing = int(parts[2]), parts[3]
                r.add_layer(r.orders[oid].pizza, ing)
                txt, kb = build_kitchen_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "oven":
                require_role(r, uid, "chef")
                oid = int(parts[2])
                r.to_oven(r.orders[oid].pizza)
                txt, kb = build_kitchen_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "takeout":
                require_role(r, uid, "chef")
                oid = int(parts[2])
                res = r.take_out(r.orders[oid].pizza, by=uid)
                if res in ("raw", "burned"):
                    r.trash(r.orders[oid].pizza, by=uid)
                    await answer(f"❌ البيتزا ({res}) وتم رميها!", show_alert=True)
                elif res == "baked_wrong":
                    r.trash(r.orders[oid].pizza, by=uid)
                    await answer("❌ المكونات خاطئة وتم رميها!", show_alert=True)
                txt, kb = build_kitchen_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "extras":
                require_role(r, uid, "packer")
                oid = int(parts[2])
                r.send_extras(oid)
                txt, kb = build_pack_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "pack":
                require_role(r, uid, "packer")
                oid, box = int(parts[2]), parts[3]
                r.pack(oid, box, by=uid)
                txt, kb = build_pack_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "deliver":
                require_role(r, uid, "driver")
                oid, house = int(parts[2]), int(parts[3])
                pay, rating = r.deliver(oid, house, by=uid)
                await answer(f"✅ تم التوصيل! +{pay} | ⭐ {rating}", show_alert=True)
                txt, kb = build_deliver_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "buy":
                require_role(r, uid, "buyer")
                item, qty = parts[2], int(parts[3])
                trip = r.start_trip(item, qty, by=uid)
                r.finish_trip(trip)
                txt, kb = build_buy_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "upgrade":
                r.buy_upgrade(uid, parts[2])
                txt, kb = build_manage_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "loan":
                r.request_rescue(uid)
                txt, kb = build_manage_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "settle":
                rep = r.settle_day()
                r.roll_daily_event()
                msg = (
                    f"🌙 *تقرير نهاية اليوم*\n"
                    f"الصافي: `{rep['net']:.1f}` | الضريبة: `{rep['tax']:.1f}`\n"
                    f"الخزينة: `{rep['treasury']:.1f}` | التقييم: `{rep['stars_before']:.2f}` ⬅️ `{rep['stars_after']:.2f}`"
                )
                if rep["closed"]:
                    msg += "\n\n💀 *أفلس المطعم وأُغلق!*"
                await send_or_edit(update, msg, main_keyboard())
            elif act == "join":
                role = parts[2]
                role_name = ROLE_AR.get(role, role)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"🙋 توظيف نفسي ({role_name})", callback_data=f"act:join_self:{role}")],
                    [InlineKeyboardButton(f"👤 توظيف شخص آخر ({role_name})", callback_data=f"act:hire_prompt:{role}")],
                    [InlineKeyboardButton("🔙 رجوع للوظائف", callback_data="view:roles")],
                ])
                await send_or_edit(
                    update,
                    f"👥 *وظيفة: {role_name}*\nاختر هل تريد توظيف نفسك أم تعيين شخص آخر:",
                    kb,
                )
            elif act == "join_self":
                role = parts[2]
                r.hire(uid, role)
                await answer(f"✅ أصبحت الآن: {ROLE_AR[role]}", show_alert=True)
                txt, kb = build_roles_view(r)
                await send_or_edit(update, txt, kb)
            elif act == "hire_prompt":
                role = parts[2]
                role_name = ROLE_AR.get(role, role)
                pending_hire[(chat_id, uid)] = role
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("❌ إلغاء", callback_data="view:roles")],
                ])
                await send_or_edit(
                    update,
                    f"👤 *توظيف في وظيفة: {role_name}*\n\n"
                    "أرسل الآن اسم المستخدم (مثال: `@username`) أو قم بالرد (Reply) على رسالة الشخص.\n"
                    "لإلغاء العملية أرسل `/cancel`.",
                    kb,
                )
            save_state()
    except GameError as e:
        await answer(f"⚠️ {e}", show_alert=True)
    except KeyError:
        await answer("⚠️ العنصر لم يعد متاحاً.", show_alert=True)
    finally:
        await answer()


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    remember_user(update.effective_user)
    if msg.reply_to_message and msg.reply_to_message.from_user:
        remember_user(msg.reply_to_message.from_user)

    chat_id = update.effective_chat.id
    uid = update.effective_user.id
    key = (chat_id, uid)
    role = pending_hire.get(key)
    if not role:
        return

    target_id: int | None = None
    target_label = ""

    # 1. Reply to a user's message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        target_id = u.id
        target_label = user_label(u.id)
    # 2. Direct text mention entity (works even without username)
    elif msg.entities:
        for ent in msg.entities:
            if ent.type == MessageEntity.TEXT_MENTION and ent.user:
                remember_user(ent.user)
                target_id = ent.user.id
                target_label = user_label(ent.user.id)
                break

    # 3. @username lookup from users the bot has seen
    if target_id is None:
        raw = (msg.text or "").strip().split()[0].lstrip("@").lower()
        if raw in known_users_by_username:
            target_id = known_users_by_username[raw]
            target_label = user_label(target_id)

    if target_id is None:
        await msg.reply_text(
            "⚠️ لم أتمكن من العثور على هذا المستخدم.\n"
            "اطلب منه إرسال أي رسالة في المحادثة أو `/start` أولاً، ثم أعد إرسال `@username` — "
            "أو قم بالرد (Reply) على إحدى رسائله.\n"
            "للإلغاء أرسل `/cancel`.",
            parse_mode="Markdown",
        )
        return

    try:
        r = get_restaurant(chat_id)
        r.hire(target_id, role)
        pending_hire.pop(key, None)
        save_state()
        txt, kb = build_roles_view(r)
        await msg.reply_text(
            f"✅ تم توظيف *{target_label}* بوظيفة *{ROLE_AR.get(role, role)}*!\n\n{txt}",
            reply_markup=kb,
            parse_mode="Markdown",
        )
    except GameError as e:
        pending_hire.pop(key, None)
        await msg.reply_text(f"⚠️ {e}")


# ----------------------------------------------------------- Background Tick
async def ticker_loop():
    while True:
        await asyncio.sleep(60)
        changed = False
        for r in list(restaurants.values()):
            if not r.closed:
                r.tick_minute()
                r.sweep_customers()
                r.sweep_warmer()
                changed = True
        if changed:
            save_state()


async def post_stop(app: Application):
    save_state()


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("start", "بدء البوت وعرض الأوامر"),
        BotCommand("new", "فتح مطعم جديد"),
        BotCommand("join", "الانضمام لوظيفة"),
        BotCommand("menu", "لوحة التحكم"),
        BotCommand("status", "حالة المطعم والمخزون"),
        BotCommand("top", "ترتيب أفضل المطاعم"),
        BotCommand("rank", "ترتيب الموظفين في المطعم"),
        BotCommand("order", "طلب بيتزا من مطعم آخر"),
        BotCommand("cancel", "إلغاء العملية الحالية"),
    ])
    app.bot_data["ticker_task"] = asyncio.create_task(ticker_loop())


def main():
    global DATA_FILE, DATABASE_URL
    load_dotenv(Path(__file__).with_name(".env"))
    DATABASE_URL = _resolve_database_url()
    DATA_FILE = _resolve_data_file()
    if DATABASE_URL:
        logger.info("Using PostgreSQL persistence via DATABASE_URL.")
    else:
        logger.info("Using data file: %s", DATA_FILE)
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        print("خطأ: لم يتم العثور على BOT_TOKEN في ملف .env", file=sys.stderr)
        sys.exit(1)

    load_state()
    app = Application.builder().token(token).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("join", cmd_join))
    app.add_handler(CommandHandler(["menu", "status"], cmd_menu))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("rank", cmd_rank))
    app.add_handler(CommandHandler("order", cmd_order))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    logger.info("Starting Pizza Empire Telegram bot...")
    app.run_polling()


if __name__ == "__main__":
    main()
