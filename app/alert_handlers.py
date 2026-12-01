import logging
import re
import sqlite3
from decimal import Decimal

import httpx
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, Message

from app.alerts import DIRECTIONS, LOOKUP, AlertStore, describe, price_unit
from app.keyboards import home_keyboard
from app.moex import TICKER_PATTERN

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)

HELP = (
    "Примеры\n"
    "/alert_add stock SBER above 300\n"
    "/alert_add bond RU000A1038V6 below 50\n\n"
    "above — цена не ниже порога, below — не выше. "
    "Для облигаций порог в процентах от номинала. "
    "Бот отправляет уведомление при первом наблюдении подходящей цены.\n\n"
    "Удалить по номеру из списка: /alert_remove 1"
)
STORAGE_ERROR = "Не удалось обратиться к настройкам уведомлений. Попробуйте позже."


async def show_alerts(message, alert_store, user_id):
    try:
        alerts = await alert_store.list(user_id)
    except sqlite3.Error:
        logging.exception("Ошибка чтения уведомлений")
        await message.answer(STORAGE_ERROR)
        return
    title = "🔔 Уведомления"
    page = title if alerts else f"{title}\nУведомлений пока нет."
    for alert in alerts:
        line = f"\n#{alert.id} {describe(alert)}"
        if alert.triggered_price is not None:
            line += " · ожидает отправки"
        if len(page) + len(line) > 3500:
            await message.answer(page)
            page = title
        page += line
    await message.answer(f"{page}\n\n{HELP}", reply_markup=home_keyboard())


@router.callback_query(F.data == "menu_alerts")
async def open_alerts(callback: CallbackQuery, alert_store: AlertStore):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await show_alerts(callback.message, alert_store, callback.from_user.id)


@router.message(Command("alerts"))
async def alerts_command(message: Message, alert_store: AlertStore):
    await show_alerts(message, alert_store, message.from_user.id)


@router.message(Command("alert_add"))
async def add_alert(message: Message, command: CommandObject, alert_store: AlertStore, client):
    args = (command.args or "").split()
    if len(args) != 4:
        await message.answer(HELP)
        return
    kind, code, direction, raw_target = args
    kind, code, direction = kind.lower(), code.upper(), direction.lower()
    if kind not in LOOKUP or direction not in DIRECTIONS or not TICKER_PATTERN.fullmatch(code):
        await message.answer(HELP)
        return
    if not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,8})?", raw_target):
        await message.answer("Введите положительную цену, например 105,25.")
        return
    target = Decimal(raw_target.replace(",", "."))
    if target <= 0:
        await message.answer("Цена должна быть больше нуля.")
        return
    try:
        quote = await LOOKUP[kind](code, client)
    except (httpx.HTTPError, ValueError):
        logging.warning("Не удалось проверить инструмент %s", code)
        await message.answer("Не удалось проверить инструмент на бирже. Попробуйте позже.")
        return
    if quote is None:
        await message.answer("Инструмент не найден. Проверьте тип и код бумаги.")
        return

    ticker = quote["ticker"]
    unit = price_unit(kind, quote)
    if not unit:
        await message.answer("Биржа не указала валюту котировки. Уведомление пока недоступно.")
        return
    target_text = format(target.normalize(), "f")
    try:
        alert_id = await alert_store.add(
            message.from_user.id, kind, ticker, direction, target_text, unit
        )
    except sqlite3.Error:
        logging.exception("Ошибка сохранения уведомления")
        await message.answer(STORAGE_ERROR)
        return
    if alert_id is None:
        await message.answer("Такое уведомление уже существует.")
        return
    await message.answer(
        f"Уведомление #{alert_id} сохранено. "
        f"{ticker} {DIRECTIONS[direction]} {target_text} {unit}."
    )


@router.message(Command("alert_remove"))
async def remove_alert(message: Message, command: CommandObject, alert_store: AlertStore):
    value = (command.args or "").strip().removeprefix("#")
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
        await message.answer("Укажите номер из /alerts. Пример: /alert_remove 1")
        return
    try:
        removed = await alert_store.remove(message.from_user.id, int(value))
    except sqlite3.Error:
        logging.exception("Ошибка удаления уведомления")
        await message.answer(STORAGE_ERROR)
        return
    await message.answer("Уведомление удалено." if removed else "Уведомление не найдено.")
