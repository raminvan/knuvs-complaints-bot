"""
Бот скарг та звернень ННІ №5 ХНУВС.
aiogram 3.x + SQLite. Запуск: python bot.py
"""
import asyncio
import hashlib
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime
from html import escape

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "300"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "complaints.db")
LOGO_PATH = os.path.join(BASE_DIR, "assets", "logo.png")

CATEGORIES = {
    "teacher": "👨‍🏫 Скарга на викладача",
    "student": "🎓 Скарга на студента / курсанта",
    "dorm": "🏢 Гуртожиток",
    "dean": "🗂 Деканат / адміністрація",
    "study": "📚 Навчальний процес",
    "infra": "🛠 Матеріально-технічна база",
    "corruption": "⚖️ Корупція / зловживання",
    "idea": "💡 Пропозиція",
    "other": "📝 Інше",
}

STATUSES = {
    "new": "🆕 Нове",
    "work": "🔄 На розгляді",
    "done": "✅ Розглянуто",
    "rejected": "❌ Відхилено",
}

# ---------------------------------------------------------------- БД
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS complaints (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            category    TEXT NOT NULL,
            anonymous   INTEGER NOT NULL,
            user_id     INTEGER,          -- NULL для анонімних
            username    TEXT,
            full_name   TEXT,
            grp         TEXT,
            text        TEXT NOT NULL,
            file_id     TEXT,
            file_type   TEXT,
            secret      TEXT NOT NULL,     -- код для перевірки статусу
            status      TEXT NOT NULL DEFAULT 'new',
            answer      TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT
        )""")


def now():
    return datetime.now().strftime("%d.%m.%Y %H:%M")


# ---------------------------------------------------------------- Стани
class Form(StatesGroup):
    category = State()
    anon = State()
    full_name = State()
    grp = State()
    text = State()
    attach = State()
    confirm = State()


class Check(StatesGroup):
    code = State()


class AdminReply(StatesGroup):
    text = State()


# ---------------------------------------------------------------- Клавіатури
def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


MAIN_KB = kb([
    [("📨 Подати звернення", "new")],
    [("📂 Мої звернення", "my"), ("🔎 Статус за кодом", "check")],
    [("ℹ️ Як це працює", "info")],
])

BACK_KB = kb([[("⬅️ Головне меню", "menu")]])
CANCEL_KB = kb([[("✖️ Скасувати", "cancel")]])


def categories_kb():
    rows = [[(name, f"cat:{key}")] for key, name in CATEGORIES.items()]
    rows.append([("✖️ Скасувати", "cancel")])
    return kb(rows)


def admin_kb(cid, anonymous):
    return kb([
        [("🔄 Взяти в роботу", f"st:work:{cid}")],
        [("✅ Розглянуто", f"st:done:{cid}"), ("❌ Відхилити", f"st:rejected:{cid}")],
        [("💬 Відповісти" + (" (анонім)" if anonymous else ""), f"reply:{cid}")],
    ])


# ---------------------------------------------------------------- Тексти
WELCOME = (
    "🛡 <b>Харківський національний університет внутрішніх справ</b>\n"
    "<b>Навчально-науковий інститут №5</b>\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "<b>Скриня звернень</b>\n\n"
    "Тут ти можеш повідомити про проблему, порушення чи несправедливість — "
    "<b>анонімно</b> або від свого імені.\n\n"
    "Кожне звернення отримує номер і розглядається відповідальними особами.\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "<i>Честь. Мужність. Закон.</i>"
)

INFO = (
    "ℹ️ <b>Як це працює</b>\n\n"
    "1️⃣ Обираєш категорію звернення.\n"
    "2️⃣ Обираєш формат — <b>анонімно</b> чи <b>з підписом</b>.\n"
    "3️⃣ Описуєш ситуацію, за бажанням додаєш фото чи файл.\n"
    "4️⃣ Отримуєш номер звернення та <b>секретний код</b>.\n\n"
    "🔒 <b>Анонімність</b>\n"
    "Для анонімних звернень бот <b>не зберігає</b> твій Telegram ID, ім'я чи нікнейм. "
    "Відповідь можна переглянути лише за секретним кодом — збережи його.\n\n"
    "✍️ <b>З підписом</b>\n"
    "Відповідь прийде тобі прямо в цей чат.\n\n"
    "⚠️ Завідомо неправдиві звернення, образи та спам не розглядаються."
)


def card(c, for_admin=False):
    who = "🕶 Анонімно" if c["anonymous"] else f"👤 {escape(c['full_name'] or '')}, гр. {escape(c['grp'] or '')}"
    if for_admin and not c["anonymous"] and c["username"]:
        who += f" (@{escape(c['username'])})"
    t = (
        f"📄 <b>Звернення №{c['id']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<b>Категорія:</b> {CATEGORIES.get(c['category'], c['category'])}\n"
        f"<b>Автор:</b> {who}\n"
        f"<b>Статус:</b> {STATUSES[c['status']]}\n"
        f"<b>Дата:</b> {c['created_at']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{escape(c['text'])}"
    )
    if c["answer"]:
        t += f"\n━━━━━━━━━━━━━━━━━━\n💬 <b>Відповідь:</b>\n{escape(c['answer'])}"
    return t


# ---------------------------------------------------------------- Роутер
router = Router()
last_sent: dict[int, float] = {}  # антиспам, лише в оперативній пам'яті


async def send_menu(target: Message, edit=False):
    if edit:
        try:
            if target.photo:
                await target.edit_caption(caption=WELCOME, reply_markup=MAIN_KB)
            else:
                await target.edit_text(WELCOME, reply_markup=MAIN_KB)
            return
        except Exception:
            pass
    if os.path.exists(LOGO_PATH):
        await target.answer_photo(FSInputFile(LOGO_PATH), caption=WELCOME, reply_markup=MAIN_KB)
    else:
        await target.answer(WELCOME, reply_markup=MAIN_KB)


async def show(cb: CallbackQuery, text, markup):
    """Показати новий екран: редагуємо текстове повідомлення або шлемо нове."""
    if cb.message.photo:
        await cb.message.answer(text, reply_markup=markup)
    else:
        try:
            await cb.message.edit_text(text, reply_markup=markup)
        except Exception:
            await cb.message.answer(text, reply_markup=markup)
    await cb.answer()


@router.message(CommandStart(), F.chat.type == "private")
async def start(m: Message, state: FSMContext):
    await state.clear()
    await send_menu(m)


@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, WELCOME, MAIN_KB)


@router.callback_query(F.data == "cancel")
async def cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "✖️ Скасовано.\n\n" + WELCOME, MAIN_KB)


@router.callback_query(F.data == "info")
async def info(cb: CallbackQuery):
    await show(cb, INFO, BACK_KB)


# ---------- Подання звернення
@router.callback_query(F.data == "new")
async def new(cb: CallbackQuery, state: FSMContext):
    left = COOLDOWN_SEC - (time.time() - last_sent.get(cb.from_user.id, 0))
    if left > 0:
        await cb.answer(f"⏳ Наступне звернення можна подати через {int(left // 60) + 1} хв.", show_alert=True)
        return
    await state.clear()
    await state.set_state(Form.category)
    await show(cb, "📨 <b>Нове звернення</b>\n\nКрок 1/4 — оберіть категорію:", categories_kb())


@router.callback_query(Form.category, F.data.startswith("cat:"))
async def pick_cat(cb: CallbackQuery, state: FSMContext):
    await state.update_data(category=cb.data.split(":")[1])
    await state.set_state(Form.anon)
    await show(cb,
               "Крок 2/4 — як подати звернення?\n\n"
               "🕶 <b>Анонімно</b> — ваші дані не зберігаються.\n"
               "✍️ <b>З підписом</b> — відповідь прийде в цей чат.",
               kb([[("🕶 Анонімно", "anon:1"), ("✍️ З підписом", "anon:0")],
                   [("✖️ Скасувати", "cancel")]]))


@router.callback_query(Form.anon, F.data.startswith("anon:"))
async def pick_anon(cb: CallbackQuery, state: FSMContext):
    anon = cb.data.endswith("1")
    await state.update_data(anonymous=anon)
    if anon:
        await state.set_state(Form.text)
        await show(cb, "Крок 3/4 — детально опишіть ситуацію:\n"
                       "<i>що сталося, коли, де, хто причетний.</i>", CANCEL_KB)
    else:
        await state.set_state(Form.full_name)
        await show(cb, "Вкажіть ваше <b>ПІБ</b>:", CANCEL_KB)


@router.message(Form.full_name, F.text)
async def get_name(m: Message, state: FSMContext):
    if len(m.text) > 100:
        return await m.answer("Занадто довго, вкажіть коротше.")
    await state.update_data(full_name=m.text.strip())
    await state.set_state(Form.grp)
    await m.answer("Вкажіть вашу <b>групу / курс</b>:", reply_markup=CANCEL_KB)


@router.message(Form.grp, F.text)
async def get_grp(m: Message, state: FSMContext):
    if len(m.text) > 50:
        return await m.answer("Занадто довго, вкажіть коротше.")
    await state.update_data(grp=m.text.strip())
    await state.set_state(Form.text)
    await m.answer("Крок 3/4 — детально опишіть ситуацію:\n"
                   "<i>що сталося, коли, де, хто причетний.</i>", reply_markup=CANCEL_KB)


@router.message(Form.text, F.text)
async def get_text(m: Message, state: FSMContext):
    if len(m.text) < 15:
        return await m.answer("Опишіть ситуацію детальніше (мінімум 15 символів).")
    if len(m.text) > 3000:
        return await m.answer("Максимум 3000 символів. Скоротіть, будь ласка.")
    await state.update_data(text=m.text.strip())
    await state.set_state(Form.attach)
    await m.answer("Крок 4/4 — за бажанням надішліть <b>фото або файл</b> як доказ.\n"
                   "Або натисніть «Пропустити».",
                   reply_markup=kb([[("⏭ Пропустити", "skip")], [("✖️ Скасувати", "cancel")]]))


async def ask_confirm(target: Message, state: FSMContext):
    d = await state.get_data()
    who = "🕶 Анонімно" if d["anonymous"] else f"👤 {escape(d['full_name'])}, гр. {escape(d['grp'])}"
    att = {"photo": "📷 фото", "document": "📎 файл"}.get(d.get("file_type"), "—")
    await state.set_state(Form.confirm)
    await target.answer(
        "🔍 <b>Перевірте звернення</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"<b>Категорія:</b> {CATEGORIES[d['category']]}\n"
        f"<b>Автор:</b> {who}\n"
        f"<b>Вкладення:</b> {att}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{escape(d['text'])}",
        reply_markup=kb([[("✅ Надіслати", "send")], [("✖️ Скасувати", "cancel")]]))


@router.message(Form.attach, F.photo)
async def get_photo(m: Message, state: FSMContext):
    await state.update_data(file_id=m.photo[-1].file_id, file_type="photo")
    await ask_confirm(m, state)


@router.message(Form.attach, F.document)
async def get_doc(m: Message, state: FSMContext):
    await state.update_data(file_id=m.document.file_id, file_type="document")
    await ask_confirm(m, state)


@router.callback_query(Form.attach, F.data == "skip")
async def skip(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await ask_confirm(cb.message, state)


@router.callback_query(Form.confirm, F.data == "send")
async def send(cb: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    anon = d["anonymous"]
    code = secrets.token_hex(4).upper()
    with db() as con:
        cur = con.execute(
            "INSERT INTO complaints (category, anonymous, user_id, username, full_name, grp, text,"
            " file_id, file_type, secret, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (d["category"], int(anon),
             None if anon else cb.from_user.id,
             None if anon else cb.from_user.username,
             d.get("full_name"), d.get("grp"), d["text"],
             d.get("file_id"), d.get("file_type"), code, now()))
        cid = cur.lastrowid
        c = con.execute("SELECT * FROM complaints WHERE id=?", (cid,)).fetchone()
    last_sent[cb.from_user.id] = time.time()

    # у чат адміністрації
    try:
        msg = await bot.send_message(ADMIN_CHAT_ID, card(c, for_admin=True), reply_markup=admin_kb(cid, anon))
        if c["file_id"]:
            sender = bot.send_photo if c["file_type"] == "photo" else bot.send_document
            await sender(ADMIN_CHAT_ID, c["file_id"], caption=f"📎 До звернення №{cid}",
                         reply_to_message_id=msg.message_id)
    except Exception as e:
        logging.error("Не вдалося надіслати в адмін-чат: %s", e)

    await cb.message.edit_text(
        f"✅ <b>Звернення №{cid} прийнято!</b>\n\n"
        f"🔑 Ваш секретний код: <code>{code}</code>\n"
        "<i>(натисніть, щоб скопіювати)</i>\n\n"
        + ("Збережіть код — лише за ним можна дізнатися статус і відповідь на анонімне звернення."
           if anon else "Відповідь прийде в цей чат. Статус також є в розділі «Мої звернення»."),
        reply_markup=BACK_KB)
    await cb.answer("Надіслано")


# ---------- Перегляд
@router.callback_query(F.data == "my")
async def my(cb: CallbackQuery):
    with db() as con:
        rows = con.execute("SELECT * FROM complaints WHERE user_id=? ORDER BY id DESC LIMIT 10",
                           (cb.from_user.id,)).fetchall()
    if not rows:
        return await show(cb, "📂 У вас немає звернень з підписом.\n\n"
                              "<i>Анонімні звернення тут не відображаються — "
                              "перевіряйте їх за секретним кодом.</i>", BACK_KB)
    text = "📂 <b>Мої звернення</b>\n\n" + "\n".join(
        f"№{r['id']} · {STATUSES[r['status']]} · {CATEGORIES.get(r['category'])}" for r in rows)
    buttons = [[(f"Відкрити №{r['id']}", f"open:{r['id']}")] for r in rows]
    buttons.append([("⬅️ Головне меню", "menu")])
    await show(cb, text, kb(buttons))


@router.callback_query(F.data.startswith("open:"))
async def open_c(cb: CallbackQuery):
    cid = int(cb.data.split(":")[1])
    with db() as con:
        c = con.execute("SELECT * FROM complaints WHERE id=? AND user_id=?", (cid, cb.from_user.id)).fetchone()
    if not c:
        return await cb.answer("Не знайдено", show_alert=True)
    await show(cb, card(c), kb([[("⬅️ Назад", "my")]]))


@router.callback_query(F.data == "check")
async def check(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Check.code)
    await show(cb, "🔎 Надішліть <b>секретний код</b> звернення:", CANCEL_KB)


@router.message(Check.code, F.text)
async def check_code(m: Message, state: FSMContext):
    await state.clear()
    with db() as con:
        c = con.execute("SELECT * FROM complaints WHERE secret=?", (m.text.strip().upper(),)).fetchone()
    if not c:
        return await m.answer("❌ Звернення з таким кодом не знайдено.", reply_markup=BACK_KB)
    await m.answer(card(c), reply_markup=BACK_KB)


# ---------- Адмін-частина
def is_admin(uid):
    return uid in ADMIN_IDS


@router.callback_query(F.data.startswith("st:"))
async def set_status(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Немає доступу", show_alert=True)
    _, st, cid = cb.data.split(":")
    cid = int(cid)
    with db() as con:
        con.execute("UPDATE complaints SET status=?, updated_at=? WHERE id=?", (st, now(), cid))
        c = con.execute("SELECT * FROM complaints WHERE id=?", (cid,)).fetchone()
    await cb.message.edit_text(card(c, for_admin=True) + f"\n\n<i>Змінив: {escape(cb.from_user.full_name)}</i>",
                               reply_markup=admin_kb(cid, c["anonymous"]))
    if c["user_id"]:
        try:
            await bot.send_message(c["user_id"], f"🔔 Статус звернення №{cid} змінено: <b>{STATUSES[st]}</b>")
        except Exception:
            pass
    await cb.answer("Оновлено")


@router.callback_query(F.data.startswith("reply:"))
async def reply_start(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Немає доступу", show_alert=True)
    cid = int(cb.data.split(":")[1])
    await state.set_state(AdminReply.text)
    await state.update_data(cid=cid)
    await cb.message.answer(f"✍️ {escape(cb.from_user.first_name)}, напишіть відповідь на звернення №{cid} "
                            "наступним повідомленням (або /cancel):")
    await cb.answer()


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Скасовано.")


@router.message(AdminReply.text, F.text)
async def reply_send(m: Message, state: FSMContext, bot: Bot):
    if not is_admin(m.from_user.id):
        return
    cid = (await state.get_data())["cid"]
    await state.clear()
    with db() as con:
        con.execute("UPDATE complaints SET answer=?, status='done', updated_at=? WHERE id=?",
                    (m.text, now(), cid))
        c = con.execute("SELECT * FROM complaints WHERE id=?", (cid,)).fetchone()
    delivered = "збережено (анонімне — автор побачить за кодом)"
    if c["user_id"]:
        try:
            await bot.send_message(c["user_id"],
                                   f"💬 <b>Відповідь на звернення №{cid}</b>\n━━━━━━━━━━━━━━━━━━\n{escape(m.text)}")
            delivered = "доставлено автору"
        except Exception:
            delivered = "не доставлено (автор заблокував бота), збережено"
    await m.answer(f"✅ Відповідь на №{cid} {delivered}.")


@router.message(Command("stats"))
async def stats(m: Message):
    if not is_admin(m.from_user.id):
        return
    with db() as con:
        total = con.execute("SELECT COUNT(*) FROM complaints").fetchone()[0]
        by_st = con.execute("SELECT status, COUNT(*) n FROM complaints GROUP BY status").fetchall()
        by_cat = con.execute("SELECT category, COUNT(*) n FROM complaints GROUP BY category ORDER BY n DESC").fetchall()
    t = f"📊 <b>Статистика</b>\nВсього: <b>{total}</b>\n\n"
    t += "\n".join(f"{STATUSES[r['status']]}: {r['n']}" for r in by_st)
    t += "\n\n" + "\n".join(f"{CATEGORIES.get(r['category'])}: {r['n']}" for r in by_cat)
    await m.answer(t)


@router.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"Chat ID: <code>{m.chat.id}</code>\nВаш ID: <code>{m.from_user.id}</code>")


@router.message(StateFilter(Form, Check), F.chat.type == "private")
async def wrong_input(m: Message):
    await m.answer("⚠️ Очікую інший тип даних. Дотримуйтесь підказки вище або натисніть «Скасувати».")


# ---------------------------------------------------------------- Запуск
async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Вкажіть BOT_TOKEN у файлі .env")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    base_url = os.getenv("WEBHOOK_BASE") or os.getenv("RENDER_EXTERNAL_URL")
    if not base_url:  # локальний запуск
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
        return

    # Режим хостингу: webhook + HTTP-сервер
    from aiohttp import ClientSession, web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

    secret = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="OK"))
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    await bot.set_webhook(f"{base_url.rstrip('/')}/webhook", secret_token=secret,
                          allowed_updates=dp.resolve_used_update_types())
    logging.info("Webhook встановлено: %s/webhook", base_url)

    # Самопінг, щоб безкоштовний інстанс не засинав
    async with ClientSession() as s:
        while True:
            await asyncio.sleep(600)
            try:
                await s.get(base_url, timeout=30)
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
