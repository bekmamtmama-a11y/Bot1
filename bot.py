import os
import sys
import secrets
import string
import asyncio
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.filters import Command, CommandStart
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiohttp import web

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
WEBHOOK_URL = (
    os.getenv("RENDER_EXTERNAL_URL", "") or os.getenv("WEBHOOK_URL", "")
).strip()
PORT = int(os.getenv("PORT") or "8080")
WEBHOOK_PATH = "/webhook"
MAX_HISTORY = 50

if not BOT_TOKEN:
    sys.exit("BOT_TOKEN is not set")

ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.lstrip("-").isdigit() else 0

CATALOG = {
    "Ссылки": [
        ("Случайный URL", "Короткая ссылка для контента", "10"),
        ("Короткая ссылка", "Персональный slug", "25"),
    ],
    "Видео": [
        ("Видео-плеер", "HTML-шаблон плеера", "150"),
        ("Лендинг", "Тёмный шаблон страницы", "80"),
    ],
    "Инструменты": [
        ("Архиватор", "Упаковка файлов", "300"),
        ("Проверка", "Статистика профиля", "50"),
    ],
}

HISTORY: dict[int, list[str]] = {}
BALANCE: dict[int, int] = {}
USERS: set[int] = set()


class TrackUser(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is not None:
            USERS.add(user.id)
        return await handler(event, data)


def gen_url() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "https://t.me/xxx/" + "".join(secrets.choice(alphabet) for _ in range(8))


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Каталог", callback_data="cat:root"),
         InlineKeyboardButton(text="Генератор ссылок", callback_data="gen:new")],
        [InlineKeyboardButton(text="Мои ссылки", callback_data="hist:view"),
         InlineKeyboardButton(text="Профиль", callback_data="profile:view")],
    ])


def catalog_menu() -> InlineKeyboardMarkup:
    kb = [[InlineKeyboardButton(text=c, callback_data=f"cat:{c}")] for c in CATALOG]
    kb.append([InlineKeyboardButton(text="Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def cat_items_menu(cat: str) -> InlineKeyboardMarkup:
    kb = [[InlineKeyboardButton(text=f"{n} — {p}", callback_data=f"buy:{cat}:{i}")]
          for i, (n, _d, p) in enumerate(CATALOG[cat])]
    kb.append([InlineKeyboardButton(text="Назад", callback_data="cat:root")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def home_text() -> str:
    return "PANEL\n\nПокупай. Генерируй. Управляй.\n\nТвоя панель управления."


def profile_text(uid: int, username: str | None) -> str:
    return (f"Профиль\n\n"
            f"ID: {uid}\n"
            f"Username: @{username or '—'}\n"
            f"Баланс: {BALANCE.get(uid, 0)}\n"
            f"Ссылок создано: {len(HISTORY.get(uid, []))}")


async def safe_edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup):
    if cb.message is None:
        await cb.answer()
        return
    try:
        await cb.bot.edit_message_text(
            text=text,
            chat_id=cb.message.chat.id,
            message_id=cb.message.message_id,
            reply_markup=kb,
        )
    except TelegramBadRequest:
        pass
    await cb.answer()


def register_handlers(dp: Dispatcher) -> None:

    @dp.message(CommandStart())
    async def start(msg: Message):
        await msg.answer(home_text(), reply_markup=main_menu())

    @dp.message(Command("admin"))
    async def admin_cmd(msg: Message):
        if ADMIN_ID == 0:
            await msg.answer("ADMIN_ID is not configured")
            return
        if msg.from_user is None or msg.from_user.id != ADMIN_ID:
            return
        total_links = sum(len(v) for v in HISTORY.values())
        top = sorted(HISTORY.items(), key=lambda kv: -len(kv[1]))[:5]
        lines = [
            "Admin Panel",
            "",
            f"Users: {len(USERS)}",
            f"Links total: {total_links}",
            f"Profiles with links: {len(HISTORY)}",
        ]
        if top:
            lines.append("")
            lines.append("Top users:")
            for uid, links in top:
                lines.append(f"  {uid}: {len(links)}")
        await msg.answer("\n".join(lines))

    @dp.callback_query(F.data == "home")
    async def home_cb(cb: CallbackQuery):
        await safe_edit(cb, home_text(), main_menu())

    @dp.callback_query(F.data == "cat:root")
    async def catalog_root(cb: CallbackQuery):
        await safe_edit(cb, "Каталог\n\nВыбери категорию:", catalog_menu())

    @dp.callback_query(F.data.startswith("cat:") & (F.data != "cat:root"))
    async def catalog_cat(cb: CallbackQuery):
        cat = cb.data.split(":", 1)[1]
        if cat not in CATALOG:
            await cb.answer("Нет категории")
            return
        await safe_edit(cb, f"{cat}\n\nВыбери товар:", cat_items_menu(cat))

    @dp.callback_query(F.data.startswith("buy:"))
    async def buy(cb: CallbackQuery):
        parts = cb.data.split(":")
        if len(parts) != 3:
            await cb.answer("Товар не найден")
            return
        _, cat, idx = parts
        if cat not in CATALOG or not idx.isdigit() or int(idx) >= len(CATALOG[cat]):
            await cb.answer("Товар не найден")
            return
        name, desc, price = CATALOG[cat][int(idx)]
        await safe_edit(
            cb,
            f"{name}\n\n{desc}\nЦена: {price}\n\nНажми «Оплатить».",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Оплатить", callback_data=f"pay:{cat}:{idx}")],
                [InlineKeyboardButton(text="Назад", callback_data=f"cat:{cat}")],
            ]),
        )

    @dp.callback_query(F.data.startswith("pay:"))
    async def pay(cb: CallbackQuery):
        await cb.answer("Платёж инициирован", show_alert=True)

    @dp.callback_query(F.data == "gen:new")
    async def gen_new(cb: CallbackQuery):
        uid = cb.from_user.id
        existing = set(HISTORY.get(uid, []))
        url = gen_url()
        while url in existing:
            url = gen_url()
        lst = HISTORY.setdefault(uid, [])
        lst.append(url)
        if len(lst) > MAX_HISTORY:
            del lst[:len(lst) - MAX_HISTORY]
        await safe_edit(
            cb,
            f"Генератор ссылок\n\nТвоя ссылка:\n{url}",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Ещё", callback_data="gen:new")],
                [InlineKeyboardButton(text="Мои ссылки", callback_data="hist:view")],
                [InlineKeyboardButton(text="Главная", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "hist:view")
    async def hist_view(cb: CallbackQuery):
        uid = cb.from_user.id
        items = HISTORY.get(uid, [])
        if not items:
            text = "Мои ссылки\n\nПока пусто."
        else:
            lines = [f"{i + 1}. {u}" for i, u in enumerate(items[-10:])]
            text = "Мои ссылки\n\n" + "\n".join(lines)
        await safe_edit(
            cb,
            text,
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Назад", callback_data="home")],
            ]),
        )

    @dp.callback_query(F.data == "profile:view")
    async def profile_view(cb: CallbackQuery):
        await safe_edit(
            cb,
            profile_text(cb.from_user.id, cb.from_user.username),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Назад", callback_data="home")],
            ]),
        )


async def on_startup(bot: Bot):
    if not WEBHOOK_URL:
        print("no webhook url, using polling")
        return
    url = WEBHOOK_URL.rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    full = url + WEBHOOK_PATH
    for attempt in range(3):
        try:
            await bot.set_webhook(full, allowed_updates=["message", "callback_query"])
            print("webhook set:", full)
            return
        except TelegramNetworkError as e:
            print(f"webhook network error (attempt {attempt + 1}):", e)
        except Exception as e:
            print(f"webhook set failed (attempt {attempt + 1}):", e)
        if attempt < 2:
            await asyncio.sleep(2)


async def health(_request):
    return web.Response(text="ok")


async def run_polling(bot: Bot, dp: Dispatcher):
    try:
        await bot.delete_webhook(drop_pending_updates=False)
    except Exception as e:
        print("delete_webhook failed:", e)
    await dp.start_polling(bot)


def main():
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.workflow_data["bot"] = bot
    dp.message.middleware.register(TrackUser())
    dp.callback_query.middleware.register(TrackUser())
    register_handlers(dp)

    if WEBHOOK_URL:
        app = web.Application()
        app.router.add_get("/", health)
        SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)
        dp.startup.register(on_startup)
        web.run_app(app, host="0.0.0.0", port=PORT)
    else:
        asyncio.run(run_polling(bot, dp))


if __name__ == "__main__":
    main()