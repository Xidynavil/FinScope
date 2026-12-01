import logging
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton

from app.financial_calendar import CalendarStore
from app.insights import money
from app.keyboards import home_keyboard
from app.portfolio import JournalError, PortfolioStore
from app.portfolio_handlers import parse_money, parse_payment, parse_record_id, validate_date

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
HELP = (
    "Запланировать: /event_add coupon SU26238RMFS4 2026-12-02 35,40 RUB\n"
    "Для дивидендов укажите dividend. Сумма — за всю выплату.\n"
    "Подтвердить получение: /event_receive 1 2026-12-02 35,40\n"
    "Удалить ожидаемое событие: /event_remove 1\n"
    "Месяц: /calendar 2026-12 · год: /calendar 2026\n"
    "Напоминание — за день до выплаты в 09:00 по Москве. "
    "Если бот был выключен, отправка произойдёт после запуска."
)


async def show_calendar(message: Message, store: PortfolioStore, user_id: int, period: str):
    if not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2})?", period):
        await message.answer(HELP)
        return
    try:
        validate_date(period + ("-01" if len(period) == 7 else "-01-01"))
        events = await CalendarStore(store.path).events(user_id)
        _, _, payments = await store.journal(user_id)
    except ValueError:
        await message.answer(HELP)
        return
    except sqlite3.Error:
        await message.answer("Не удалось открыть календарь. Попробуйте позже.")
        return
    lines = [f"Финансовый календарь · {period}", "Полученные выплаты"]
    actual = defaultdict(Decimal)
    for payment_id, kind, ticker, day, amount, currency in reversed(payments):
        if day.startswith(period):
            label = "Купон" if kind == "coupon" else "Дивиденды"
            lines.append(f"{day} · {ticker} · {label} · {money(Decimal(amount))} {currency} · выплата #{payment_id}")
            actual[currency] += Decimal(amount)
    if not actual:
        lines.append("Полученных выплат за период нет.")
    for currency, amount in sorted(actual.items()):
        lines.append(f"Получено: {money(amount)} {currency}")
    lines.append("\nОжидаемые события")
    expected = defaultdict(Decimal)
    for event_id, kind, ticker, day, amount, currency, _ in events:
        if day.startswith(period):
            label = "Купон" if kind == "coupon" else "Дивиденды"
            lines.append(f"#{event_id} · {day} · {ticker} · {label} · {money(Decimal(amount))} {currency}")
            expected[currency] += Decimal(amount)
    if not expected:
        lines.append("Ожидаемых событий за период нет.")
    for currency, amount in sorted(expected.items()):
        lines.append(f"Ожидается: {money(amount)} {currency}")
    lines.extend(["\nИсточник — личный журнал и события пользователя.", HELP])
    page = ""
    for line in lines:
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = ""
        page = f"{page}\n{line}" if page else line
    keyboard = home_keyboard()
    keyboard.inline_keyboard.insert(0, [
        InlineKeyboardButton(text="Запланировать выплату", callback_data="new_event"),
        InlineKeyboardButton(text="События: получить / удалить", callback_data="manage_event_list_0"),
    ])
    await message.answer(page, reply_markup=keyboard)


@router.message(Command("calendar"))
async def calendar_command(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    period = (command.args or "").strip() or datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m")
    await show_calendar(message, portfolio_store, message.from_user.id, period)


@router.callback_query(F.data == "menu_calendar")
async def calendar_menu(callback: CallbackQuery, portfolio_store: PortfolioStore):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await show_calendar(callback.message, portfolio_store, callback.from_user.id,
                        datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m"))


@router.message(Command("event_add", "event_remove", "event_receive"))
async def event_command(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    action = command.command.lower()
    fields = (command.args or "").split()
    try:
        if action == "event_add":
            details = parse_payment(fields)
            if details[2] < datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat():
                raise ValueError
        elif action == "event_remove":
            raw_id, = fields
            event_id = parse_record_id(raw_id)
        else:
            raw_id, day, raw_amount = fields
            event_id = parse_record_id(raw_id)
            validate_date(day)
            if day > datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat():
                raise ValueError
            amount = parse_money(raw_amount)
            if amount <= 0:
                raise ValueError
    except ValueError:
        await message.answer(HELP)
        return
    store = CalendarStore(portfolio_store.path)
    try:
        if action == "event_add":
            event_id = await store.add(message.from_user.id, details, message.message_id)
            text = f"Событие #{event_id} сохранено." if event_id else "Это сообщение уже обработано."
        elif action == "event_remove":
            removed = await store.remove(message.from_user.id, event_id)
            text = "Событие удалено." if removed else "Ожидаемое событие не найдено."
        else:
            payment_id = await store.receive(message.from_user.id, event_id, day, format(amount, "f"))
            text = f"Получение записано. Выплата #{payment_id} добавлена в журнал."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.warning("Ошибка изменения календаря")
        text = "Не удалось изменить календарь. Попробуйте позже."
    await message.answer(text, reply_markup=home_keyboard())
