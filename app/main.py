import asyncio
import logging
import os
import sys
from pathlib import Path

# PyCharm may execute this file directly from any working directory.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, ForceReply, Message, MenuButtonWebApp, WebAppInfo
from app.miniapp_config import miniapp_url
from dotenv import load_dotenv

from app.access import AccessMiddleware, allowed_users

from app.alert_handlers import router as alerts_router
from app.alerts import AlertStore, monitor_alerts
from app.bonds import clean_unit_price, full_unit_price, get_bond
from app.insight_handlers import router as insights_router, show_insights
from app.import_handlers import router as import_router
from app.financial_calendar import CalendarStore, monitor_calendar
from app.calendar_handlers import router as calendar_router
from app.planning_handlers import router as planning_router
from app.privacy_handlers import router as privacy_router
from app.dialogs import ClearDialogOnNavigation, router as dialogs_router
from app.keyboards import home_keyboard, main_keyboard, search_results_keyboard, stocks_keyboard
from app.moex import TICKER_PATTERN, get_stock, search_stocks
from app.portfolio import PortfolioStore
from app.portfolio_handlers import router as portfolio_router

from app.records import router as records_router

PROJECT_DIR = Path(__file__).resolve().parents[1]
SEARCH_PROMPT = "Введите тикер или название компании, например SBER или Сбербанк."
BOND_PROMPT = "Введите код или ISIN облигации, например SU26238RMFS4 или RU000A1038V6."
SOURCE = "Источник: Московская биржа. Данные могут поступать с задержкой."
dp = Dispatcher(events_isolation=SimpleEventIsolation())
dp.callback_query.outer_middleware(ClearDialogOnNavigation())
dp.include_router(dialogs_router)
dp.include_router(records_router)
dp.include_router(portfolio_router)
dp.include_router(insights_router)
dp.include_router(import_router)
dp.include_router(calendar_router)
dp.include_router(planning_router)
dp.include_router(privacy_router)
market_router = Router()


async def market_available(event: Message | CallbackQuery, market_enabled: bool = False) -> bool:
    return market_enabled


async def market_disabled(event: Message | CallbackQuery, market_enabled: bool = False) -> bool:
    return not market_enabled


for router in (market_router, alerts_router):
    router.message.filter(market_available)
    router.callback_query.filter(market_available)
    dp.include_router(router)


@dp.message(Command("stock", "search", "bond", "alerts", "alert_add", "alert_remove"), market_disabled)
async def disabled_market_command(message: Message):
    await message.answer("Рыночные функции сейчас отключены. Портфель доступен через /portfolio.")


@dp.callback_query(
    F.data.in_({"menu_stocks", "search_stock", "menu_bonds", "menu_alerts"}) | F.data.startswith("stock_"),
    market_disabled,
)
async def disabled_market_button(callback: CallbackQuery):
    await callback.answer("Рыночные функции сейчас отключены.", show_alert=True)


@dp.message(CommandStart())
async def start_handler(message: Message, portfolio_store: PortfolioStore, market_enabled: bool = False):
    if message.chat.type == ChatType.PRIVATE and message.from_user is not None:
        await show_insights(message, portfolio_store, message.from_user.id, market_enabled=market_enabled)
        return
    await message.answer("📊 FinScope\n\nВыберите раздел:", reply_markup=main_keyboard(market_enabled, include_miniapp=False))


@dp.message(Command("app"))
async def open_miniapp(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Откройте личный чат с ботом.")
        return
    if miniapp_url() is None:
        await message.answer("Mini App ещё не подключено к HTTPS-адресу. Разделы бота доступны через /start.")
        return
    await message.answer("Откройте инвестиционный кабинет.", reply_markup=main_keyboard())


async def send_stock(message, ticker, client, *, search_if_missing=False):
    try:
        stock = await get_stock(ticker, client)
    except (httpx.HTTPError, ValueError) as error:
        logging.error("Ошибка котировки MOEX (%s)", type(error).__name__)
        await message.answer("Не удалось получить данные биржи. Попробуйте позже.")
        return

    if stock is None:
        if search_if_missing:
            await send_stock_results(message, ticker, client)
        else:
            await message.answer("Акция не найдена.")
        return

    currency = "₽" if stock["unit"] == "RUB" else stock["unit"] or "(валюта неизвестна)"
    price = stock["price"]
    price_text = f"{price:.2f} {currency}" if price is not None else "Нет данных"
    change = stock["change"]
    change_text = f"{change:+.2f}%" if change is not None else "Нет данных"
    await message.answer(
        f"📈 {stock['name']} ({stock['ticker']})\n\n"
        f"💰 Цена: {price_text}\n"
        f"📌 {stock['price_label']}\n"
        f"📊 Изменение: {change_text}\n\n"
        f"{SOURCE}",
        reply_markup=stocks_keyboard(),
    )


async def send_stock_results(message, query, client):
    if not 1 <= len(query) <= 100:
        await message.answer(SEARCH_PROMPT)
        return
    try:
        matches = await search_stocks(client, query)
    except (httpx.HTTPError, ValueError) as error:
        logging.error("Ошибка поиска MOEX (%s)", type(error).__name__)
        await message.answer("Поиск временно недоступен. Попробуйте позже.")
        return
    if not matches:
        await message.answer("Акции по этому запросу не найдены.", reply_markup=stocks_keyboard())
        return
    await message.answer("Найденные акции:", reply_markup=search_results_keyboard(matches))


@market_router.message(Command("stock"))
async def stock_command(message: Message, command: CommandObject, client):
    query = (command.args or "").strip()
    if not query:
        await message.answer("Пример: /stock SBER или /search Сбербанк")
    elif TICKER_PATTERN.fullmatch(query.upper()):
        await send_stock(message, query.upper(), client, search_if_missing=True)
    else:
        await send_stock_results(message, query, client)


@market_router.message(Command("search"))
async def search_command(message: Message, command: CommandObject, client):
    await send_stock_results(message, (command.args or "").strip(), client)


@market_router.callback_query(F.data == "menu_stocks")
async def open_stocks(callback: CallbackQuery):
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer("📈 Акции", reply_markup=stocks_keyboard())


@market_router.callback_query(F.data == "search_stock")
async def search_prompt(callback: CallbackQuery):
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.reply(SEARCH_PROMPT, reply_markup=ForceReply())


@market_router.message(F.text, ~F.text.startswith("/"), F.reply_to_message.text == SEARCH_PROMPT)
async def search_reply(message: Message, bot: Bot, client):
    sender = message.reply_to_message.from_user
    if sender is not None and sender.id == bot.id:
        await send_stock_results(message, message.text.strip(), client)


@market_router.callback_query(F.data.startswith("stock_"))
async def stock_selected(callback: CallbackQuery, client):
    await callback.answer()
    ticker = callback.data.removeprefix("stock_")
    if isinstance(callback.message, Message) and TICKER_PATTERN.fullmatch(ticker):
        await send_stock(callback.message, ticker, client)


def format_bond_value(value, unit=None, precision=2):
    if value is None:
        return "Нет данных"
    return f"{value:.{precision}f} {unit}" if unit else f"{value:.{precision}f}"


async def send_bond(message, code, client):
    code = code.strip().upper()
    if not TICKER_PATTERN.fullmatch(code):
        await message.answer("Пример: /bond SU26238RMFS4 или /bond RU000A1038V6")
        return
    try:
        bond = await get_bond(code, client)
    except (httpx.HTTPError, ValueError) as error:
        logging.error("Ошибка загрузки облигации MOEX (%s)", type(error).__name__)
        await message.answer("Не удалось получить данные биржи. Попробуйте позже.")
        return
    if bond is None:
        await message.answer("Облигация не найдена среди торгуемых выпусков Московской биржи.")
        return

    price = format_bond_value(bond["price"], "%", precision=4)
    currency = bond["face_unit"]
    if bond["price"] is not None:
        price += f" ({bond['price_label'].lower()})"
    await message.answer(
        f"📊 {bond['name']} ({bond['ticker']})\n"
        f"ISIN: {bond['isin'] or 'Нет данных'}\n\n"
        f"Цена от номинала: {price}\n"
        f"Чистая цена за бумагу: {format_bond_value(clean_unit_price(bond), currency)}\n"
        f"Цена с НКД за бумагу: {format_bond_value(full_unit_price(bond), currency)}\n"
        f"Доходность по последней сделке (MOEX): {format_bond_value(bond['trade_yield'], '%')}\n"
        "Доходность к погашению и оферте бот самостоятельно не рассчитывает.\n"
        f"Номинал: {format_bond_value(bond['face_value'], bond['face_unit'])}\n"
        f"НКД: {format_bond_value(bond['accrued_interest'], bond['settlement_unit'])}\n"
        f"Купон: {format_bond_value(bond['coupon'], bond['face_unit'])}\n"
        f"Ближайший купон: {bond['next_coupon'] or 'Нет данных'}\n"
        f"Дата погашения: {bond['maturity'] or 'Нет данных'}\n\n"
        f"{SOURCE}",
        reply_markup=home_keyboard(),
    )


@market_router.message(Command("bond"))
async def bond_command(message: Message, command: CommandObject, client):
    await send_bond(message, command.args or "", client)


@market_router.callback_query(F.data == "menu_bonds")
async def open_bonds(callback: CallbackQuery):
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.reply(BOND_PROMPT, reply_markup=ForceReply())


@market_router.message(F.text, ~F.text.startswith("/"), F.reply_to_message.text == BOND_PROMPT)
async def bond_reply(message: Message, bot: Bot, client):
    sender = message.reply_to_message.from_user
    if sender is not None and sender.id == bot.id:
        await send_bond(message, message.text, client)


@dp.callback_query(F.data == "menu_home")
async def back_home(callback: CallbackQuery, portfolio_store: PortfolioStore, market_enabled: bool = False):
    await callback.answer()
    if isinstance(callback.message, Message):
        if callback.message.chat.type == ChatType.PRIVATE:
            await show_insights(callback.message, portfolio_store, callback.from_user.id,
                                market_enabled=market_enabled)
        else:
            await callback.message.answer("Главное меню FinScope", reply_markup=main_keyboard(market_enabled, include_miniapp=False))


async def main():
    load_dotenv(PROJECT_DIR / ".env")
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN не найден")

    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    url = miniapp_url()
    access = AccessMiddleware(allowed_users(os.getenv("FINSCOPE_ALLOWED_USERS")))
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)
    db_path = Path(os.environ.get("FINSCOPE_DB_PATH") or PROJECT_DIR / "finscope.sqlite3")
    portfolio_store = PortfolioStore(db_path)
    await portfolio_store.initialize()
    market_enabled = os.getenv("FINSCOPE_ENABLE_MOEX") == "1"
    polling_options = dict(
        portfolio_store=portfolio_store, market_enabled=market_enabled,
        close_bot_session=False, tasks_concurrency_limit=32,
    )
    async with Bot(token=token) as bot:
        if url:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="FinScope", web_app=WebAppInfo(url=url)))
        async with asyncio.TaskGroup() as calendar_tasks:
            calendar_worker = calendar_tasks.create_task(
                monitor_calendar(bot, CalendarStore(portfolio_store.path), access.allowed_users)
            )
            try:
                if not market_enabled:
                    await dp.start_polling(bot, client=None, **polling_options)
                    return
                alert_store = AlertStore(portfolio_store.path)
                await alert_store.initialize()
                async with httpx.AsyncClient(timeout=15) as client, asyncio.TaskGroup() as tasks:
                    worker = tasks.create_task(monitor_alerts(bot, alert_store, client, access.allowed_users))
                    try:
                        await dp.start_polling(bot, client=client, alert_store=alert_store, **polling_options)
                    finally:
                        worker.cancel()
            finally:
                calendar_worker.cancel()


if __name__ == "__main__":
    asyncio.run(main())
