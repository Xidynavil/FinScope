import logging
import re
import sqlite3

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, Message

from app.insights import ASSETS, analytics_lines, dashboard_lines, summarize
from app.keyboards import main_keyboard
from app.moex import TICKER_PATTERN
from app.portfolio import PortfolioStore
from app.portfolio_handlers import parse_money, validate_date

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
PRICE_HELP = (
    "Ручная оценка\n\n"
    "Укажите тип бумаги, код из портфеля, дату цены, сумму за одну бумагу и валюту. "
    "Для облигаций вводите полную цену с НКД.\n\n"
    "/price_set stock SBER 2026-11-18 300 RUB\n"
    "/price_remove stock SBER"
)


async def show_insights(message: Message, store: PortfolioStore, user_id: int,
                        *, analytics: bool = False, market_enabled: bool = False):
    try:
        snapshot = await store.dashboard_data(user_id)
    except sqlite3.Error:
        logging.exception("Ошибка загрузки аналитики")
        await message.answer("Не удалось загрузить данные. Попробуйте позже.")
        return
    summary = summarize(snapshot)
    render = analytics_lines if analytics else dashboard_lines
    page = ""
    for line in render(summary):
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = ""
        page = f"{page}\n{line}" if page else line
    await message.answer(page, reply_markup=main_keyboard(market_enabled))


@router.message(Command("dashboard", "analytics"))
async def insights_command(message: Message, command: CommandObject, portfolio_store: PortfolioStore,
                           market_enabled: bool = False):
    await show_insights(message, portfolio_store, message.from_user.id,
                        analytics=command.command.lower() == "analytics", market_enabled=market_enabled)


@router.callback_query(F.data.in_({"menu_dashboard", "menu_analytics", "menu_manual_price"}))
async def insights_button(callback: CallbackQuery, portfolio_store: PortfolioStore,
                          market_enabled: bool = False):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    if callback.data == "menu_manual_price":
        await message.answer(PRICE_HELP, reply_markup=main_keyboard(market_enabled))
    else:
        await show_insights(message, portfolio_store, callback.from_user.id,
                            analytics=callback.data == "menu_analytics", market_enabled=market_enabled)


@router.message(Command("price_set", "price_remove"))
async def manual_price(message: Message, command: CommandObject, portfolio_store: PortfolioStore,
                       market_enabled: bool = False):
    setting = command.command.lower() == "price_set"
    try:
        kind, ticker, *fields = (command.args or "").split()
        kind, ticker = kind.lower(), ticker.upper()
        if kind not in ASSETS or not TICKER_PATTERN.fullmatch(ticker):
            raise ValueError
        if setting:
            day, raw_price, currency = fields
            validate_date(day)
            price, currency = parse_money(raw_price), currency.upper()
            if price <= 0 or not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError
        elif fields:
            raise ValueError
    except ValueError:
        await message.answer(PRICE_HELP, reply_markup=main_keyboard(market_enabled))
        return

    user_id = message.from_user.id
    try:
        if setting:
            saved = await portfolio_store.set_manual_price(user_id, kind, ticker, format(price, "f"), currency, day)
            response = "Оценочная цена сохранена." if saved else "Открытая позиция с таким кодом не найдена."
        else:
            deleted = await portfolio_store.remove_manual_price(user_id, kind, ticker)
            response = "Оценочная цена удалена." if deleted else "Оценочная цена не найдена."
    except sqlite3.Error:
        logging.exception("Ошибка сохранения ручной цены")
        response = "Не удалось изменить оценку. Попробуйте позже."
    await message.answer(response, reply_markup=main_keyboard(market_enabled))
