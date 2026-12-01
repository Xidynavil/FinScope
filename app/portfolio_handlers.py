import asyncio
import logging
import re
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import Decimal

import httpx
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, Message

from app.bonds import clean_unit_price, get_bond
from app.keyboards import portfolio_keyboard
from app.moex import TICKER_PATTERN, get_stock
from app.portfolio import JournalError, PortfolioStore
from app.profit import average_cost, journal_results, open_profit

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)

LOOKUP = {"stock": get_stock, "bond": get_bond}
LABELS = {"stock": "акция", "bond": "облигация"}
SET_HELP = (
    "Добавить позицию или задать новое количество\n"
    "/portfolio_set stock SBER 10\n"
    "/portfolio_set bond SU26238RMFS4 5"
)
REMOVE_HELP = (
    "Удалить позицию по коду из списка\n"
    "/portfolio_remove stock SBER\n"
    "/portfolio_remove bond SU26238RMFS4"
)
STORAGE_ERROR = "Не удалось обратиться к портфелю. Попробуйте позже."


async def show_portfolio(message, portfolio_store, user_id, market_enabled):
    try:
        positions = await portfolio_store.positions(user_id)
    except sqlite3.Error:
        logging.exception("Ошибка чтения портфеля")
        await message.answer(STORAGE_ERROR)
        return
    page = "💼 Мой портфель"
    if not positions:
        page += "\nПортфель пуст."
    for kind, ticker, quantity in positions:
        line = f"\n{ticker} · {LABELS[kind]} · {quantity} шт."
        if len(page) + len(line) > 3500:
            await message.answer(page)
            page = "💼 Мой портфель"
        page += line
    await message.answer(
        f"{page}\n\n{SET_HELP}\n\n{REMOVE_HELP}",
        reply_markup=portfolio_keyboard(market_enabled),
    )


@router.callback_query(F.data == "menu_portfolio")
async def open_portfolio(callback: CallbackQuery, portfolio_store: PortfolioStore, market_enabled=False):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await show_portfolio(callback.message, portfolio_store, callback.from_user.id, market_enabled)


@router.message(Command("portfolio"))
async def portfolio_command(message: Message, portfolio_store: PortfolioStore, market_enabled=False):
    await show_portfolio(message, portfolio_store, message.from_user.id, market_enabled)


async def fetch_quote(client, kind, ticker, limit):
    async with limit:
        try:
            return await LOOKUP[kind](ticker, client)
        except (httpx.HTTPError, ValueError):
            logging.warning("Не удалось получить котировку %s для оценки портфеля", ticker)
            return None


def valuation_lines(positions, quotes):
    totals = defaultdict(Decimal)
    accrued_totals = defaultdict(Decimal)
    excluded = missing_accrued = 0
    for (kind, ticker, quantity), quote in zip(positions, quotes, strict=True):
        line = f"{ticker} · {quantity} шт."
        if quote is None or quote["price"] is None:
            excluded += 1
            yield f"{line} — цена недоступна"
            continue

        unit_price = quote["price"] if kind == "stock" else clean_unit_price(quote)
        unit = quote["unit"] if kind == "stock" else quote["face_unit"]
        if not unit or unit_price is None:
            excluded += 1
            yield f"{line} — недостаточно данных для расчёта"
            continue

        value = unit_price * quantity
        totals[unit] += value
        line += f" — {value:,.2f} {unit}"
        if quote["last"] is None:
            line += " (предыдущее закрытие)"

        if kind == "bond":
            accrued, currency = quote["accrued_interest"], quote["settlement_unit"]
            if accrued is None or not currency:
                missing_accrued += 1
                line += " · НКД недоступен"
            else:
                amount = accrued * quantity
                accrued_totals[currency] += amount
                line += f" · НКД {amount:,.2f} {currency}"
        yield line

    yield ""
    if totals:
        yield "Стоимость по валютам (без НКД)"
        for unit, value in sorted(totals.items()):
            yield f"{value:,.2f} {unit}"
    else:
        yield "Стоимость рассчитать не удалось."
    if accrued_totals:
        yield "Доступный НКД отдельно"
        for unit, value in sorted(accrued_totals.items()):
            yield f"{value:,.2f} {unit}"
    if excluded:
        yield f"Позиций вне итога: {excluded}."
    if missing_accrued:
        yield f"Оценённых облигаций без данных о НКД: {missing_accrued}."
    yield "Источник котировок: Московская биржа. Данные могут поступать с задержкой."


@router.callback_query(F.data == "portfolio_value")
async def portfolio_value(callback: CallbackQuery, portfolio_store: PortfolioStore, client, market_enabled=False):
    if not market_enabled:
        await callback.answer("Рыночная оценка сейчас отключена.", show_alert=True)
        return
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    try:
        positions = await portfolio_store.positions(callback.from_user.id)
    except sqlite3.Error:
        logging.exception("Ошибка чтения портфеля")
        await message.answer(STORAGE_ERROR)
        return
    if not positions:
        await message.answer("Портфель пуст.", reply_markup=portfolio_keyboard(market_enabled))
        return

    limit = asyncio.Semaphore(5)
    quotes = await asyncio.gather(*(
        fetch_quote(client, kind, ticker, limit) for kind, ticker, _ in positions
    ))
    title = "Рыночная оценка портфеля"
    page = title
    for line in valuation_lines(positions, quotes):
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = title
        page += f"\n{line}"
    await message.answer(page, reply_markup=portfolio_keyboard(market_enabled))


@router.callback_query(F.data == "portfolio_profit")
async def portfolio_profit(callback: CallbackQuery, portfolio_store: PortfolioStore, client, market_enabled=False):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    try:
        openings, trades, payments = await portfolio_store.journal(callback.from_user.id)
    except sqlite3.Error:
        logging.exception("Ошибка чтения журнала")
        await message.answer(STORAGE_ERROR)
        return
    results = journal_results(openings, trades)
    if not results and not payments:
        await message.answer("Для расчёта внесите сделки, начальный остаток или выплаты в журнал.",
                             reply_markup=portfolio_keyboard(market_enabled))
        return

    limit = asyncio.Semaphore(5)
    keys = [key for key, result in results.items() if market_enabled and result.lots]
    quotes = dict(zip(keys, await asyncio.gather(*(
        fetch_quote(client, kind, ticker, limit) for kind, ticker in keys
    )), strict=True))
    title = "Прибыль и убыток по журналу сделок"
    page = title
    totals = defaultdict(Decimal)
    partial = False
    for (kind, ticker), result in sorted(results.items()):
        lines = [f"{ticker} · {LABELS[kind]}"]
        for currency, amount in sorted(result.realized.items()):
            lines.append(f"По продажам: {amount:+,.2f} {currency}")
            totals[currency] += amount
        if result.skipped_sales:
            partial = True
            lines.append(f"Продаж без сопоставимой себестоимости: {result.skipped_sales}")
        if result.lots:
            average = average_cost(result.lots)
            if average is not None:
                amount, currency = average
                lines.append(f"Средняя себестоимость остатка: {amount:,.2f} {currency}/шт.")
            if market_enabled:
                quote = quotes[kind, ticker]
                profit, missing = open_profit(kind, result.lots, quote)
                if profit is None:
                    partial = True
                    lines.append(f"По открытой позиции: {missing}")
                else:
                    amount, currency = profit
                    totals[currency] += amount
                    basis = " (цена предыдущего закрытия)" if quote["last"] is None else ""
                    lines.append(f"По открытой позиции: {amount:+,.2f} {currency}{basis}")
        block = "\n\n" + "\n".join(lines)
        if len(page) + len(block) > 3500:
            await message.answer(page)
            page = title
        page += block
    dividends = defaultdict(Decimal)
    coupons = defaultdict(Decimal)
    for _, kind, _, _, amount, currency in payments:
        value = Decimal(amount)
        (dividends if kind == "dividend" else coupons)[currency] += value
        totals[currency] += value
    summary = ["", "Полученные выплаты"]
    for label, amounts in (("Дивиденды", dividends), ("Купоны", coupons)):
        for currency, amount in sorted(amounts.items()):
            summary.append(f"{label}: +{amount:,.2f} {currency}")
    if not payments:
        summary.append("Выплат в журнале нет.")
    if totals:
        scope = "Итог по валютам" if market_enabled else "Итог по продажам и выплатам"
        summary.append(f"\nЧастичный итог ({scope.lower()})" if partial else f"\n{scope}")
        for currency, amount in sorted(totals.items()):
            summary.append(f"{amount:+,.2f} {currency}")
    summary.append(
        "\nFIFO с учётом записанных комиссий. "
        + ("Оценка облигаций включает НКД. " if market_enabled else "Рыночная оценка отключена. ")
        + "Выплаты учтены в сумме, указанной в журнале."
    )
    for line in summary:
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = title
        page += f"\n{line}"
    await message.answer(page, reply_markup=portfolio_keyboard(market_enabled))


@router.message(Command("portfolio_set"))
async def portfolio_set(
    message: Message, command: CommandObject, portfolio_store: PortfolioStore, client, market_enabled=False,
):
    args = (command.args or "").split()
    if len(args) != 3:
        await message.answer(SET_HELP)
        return
    kind, code, raw_quantity = args
    kind, code = kind.lower(), code.upper()
    if kind not in LOOKUP or not TICKER_PATTERN.fullmatch(code):
        await message.answer(SET_HELP)
        return
    if not re.fullmatch(r"[0-9]{1,12}", raw_quantity) or int(raw_quantity) == 0:
        await message.answer("Укажите целое положительное количество бумаг, до 12 цифр.")
        return
    quantity = int(raw_quantity)
    ticker = await resolve_trade_ticker(message, client, kind, code, market_enabled)
    if ticker is None:
        return
    try:
        await portfolio_store.set_position(message.from_user.id, kind, ticker, quantity)
    except JournalError as error:
        await message.answer(str(error))
        return
    except sqlite3.Error:
        logging.exception("Ошибка сохранения позиции")
        await message.answer(STORAGE_ERROR)
        return
    await message.answer(f"Сохранено: {ticker} · {quantity} шт.")


@router.message(Command("portfolio_remove"))
async def portfolio_remove(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    args = (command.args or "").split()
    if len(args) != 2:
        await message.answer(REMOVE_HELP)
        return
    kind, ticker = args[0].lower(), args[1].upper()
    if kind not in LOOKUP or not TICKER_PATTERN.fullmatch(ticker):
        await message.answer(REMOVE_HELP)
        return
    try:
        removed = await portfolio_store.remove_position(message.from_user.id, kind, ticker)
    except JournalError as error:
        await message.answer(str(error))
        return
    except sqlite3.Error:
        logging.exception("Ошибка удаления позиции")
        await message.answer(STORAGE_ERROR)
        return
    await message.answer("Позиция удалена." if removed else "Позиция не найдена.")


TRADE_HELP = (
    "Покупка: /trade_add stock SBER 2026-11-17 buy 10 300 RUB 5\n"
    "Продажа: /trade_add stock SBER 2026-11-18 sell 3 310 RUB 2\n"
    "Исправить: /trade_edit 1 2026-11-17 buy 10 299 RUB 5\n"
    "Удалить: /trade_remove 1\n"
    "Начальный остаток: /trade_open stock SBER 10\n"
    "С себестоимостью: /trade_open stock SBER 10 295 RUB\n\n"
    "Для облигаций укажите bond и используйте один и тот же код бумаги во всех записях. "
    "Цена и себестоимость задаются денежной суммой за бумагу. Для облигаций включайте НКД. "
    "Комиссия указывается за всю сделку в той же валюте. "
    "Начальный остаток учитывается до первой сделки в журнале."
)

PAYMENT_HELP = (
    "Дивиденды: /payment_add dividend SBER 2026-11-17 320 RUB\n"
    "Купон: /payment_add coupon SU26238RMFS4 2026-11-18 35,40 RUB\n"
    "Исправить: /payment_edit 1 dividend SBER 2026-11-17 315 RUB\n"
    "Удалить выплату: /payment_remove 1\n"
    "Указывайте биржевой код и всю фактически полученную сумму."
)


async def show_journal(message, portfolio_store, user_id, market_enabled):
    try:
        openings, trades, payments = await portfolio_store.journal(user_id)
    except sqlite3.Error:
        logging.exception("Ошибка чтения журнала")
        await message.answer(STORAGE_ERROR)
        return
    title = "Журнал сделок"
    lines = [
        f"{ticker} · начальный остаток {quantity} шт. · "
        + (f"{cost} {currency}/шт." if cost is not None else "себестоимость неизвестна")
        for _, ticker, quantity, cost, currency in openings
    ]
    sides = {"buy": "покупка", "sell": "продажа"}
    lines.extend(
        f"#{trade_id} · {day} · {ticker} · {sides[side]} · {quantity} шт. × "
        f"{price} {currency} · комиссия {fee} {currency}"
        for trade_id, day, side, ticker, quantity, price, currency, fee, _ in trades
    )
    labels = {"dividend": "дивиденды", "coupon": "купон"}
    lines.extend(
        f"Выплата #{payment_id} · {day} · {ticker} · {labels[kind]} · {amount} {currency}"
        for payment_id, kind, ticker, day, amount, currency in payments
    )
    page = title
    for line in lines or ["Записей пока нет."]:
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = title
        page += f"\n{line}"
    help_text = f"{TRADE_HELP}\n\n{PAYMENT_HELP}"
    if len(page) + len(help_text) + 2 > 3800:
        await message.answer(page)
        page = help_text
    else:
        page += f"\n\n{help_text}"
    await message.answer(page, reply_markup=portfolio_keyboard(market_enabled))


@router.callback_query(F.data == "trade_history")
async def open_journal(callback: CallbackQuery, portfolio_store: PortfolioStore, market_enabled=False):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await show_journal(callback.message, portfolio_store, callback.from_user.id, market_enabled)


@router.message(Command("trades"))
async def trades_command(message: Message, portfolio_store: PortfolioStore, market_enabled=False):
    await show_journal(message, portfolio_store, message.from_user.id, market_enabled)


def parse_money(raw):
    if not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,8})?", raw):
        raise ValueError
    return Decimal(raw.replace(",", "."))


def parse_trade(args):
    day, side, size, raw_price, currency, raw_fee = args
    validate_date(day)
    price, fee = parse_money(raw_price), parse_money(raw_fee)
    currency = currency.upper()
    if (side not in {"buy", "sell"} or not re.fullmatch(r"[0-9]{1,12}", size)
            or int(size) == 0 or price == 0 or not re.fullmatch(r"[A-Z]{3}", currency)):
        raise ValueError
    return day, side, int(size), format(price, "f"), currency, format(fee, "f")


def validate_date(day):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError
    date.fromisoformat(day)


def parse_record_id(value):
    value = value.removeprefix("#")
    if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
        raise ValueError
    return int(value)


async def resolve_trade_ticker(message, client, kind, code, market_enabled):
    if not market_enabled:
        return code
    try:
        quote = await LOOKUP[kind](code, client)
    except (httpx.HTTPError, ValueError):
        await message.answer("Не удалось проверить инструмент на бирже. Попробуйте позже.")
        return None
    if quote is None:
        await message.answer("Инструмент не найден. Проверьте тип и код бумаги.")
        return None
    return quote["ticker"]


@router.message(Command("trade_add", "trade_open"))
async def record_trade(message: Message, command: CommandObject, portfolio_store: PortfolioStore, client, market_enabled=False):
    args = (command.args or "").split()
    opening = command.command.lower() == "trade_open"
    try:
        kind, code, *fields = args
        kind, code = kind.lower(), code.upper()
        if kind not in LOOKUP or not TICKER_PATTERN.fullmatch(code):
            raise ValueError
        if opening:
            if len(fields) not in (1, 3) or not re.fullmatch(r"[0-9]{1,12}", fields[0]):
                raise ValueError
            quantity = int(fields[0])
            cost = currency = None
            if len(fields) == 3:
                cost, currency = format(parse_money(fields[1]), "f"), fields[2].upper()
                if quantity == 0 or not re.fullmatch(r"[A-Z]{3}", currency):
                    raise ValueError
        else:
            details = parse_trade(fields)
    except ValueError:
        await message.answer(TRADE_HELP)
        return
    ticker = await resolve_trade_ticker(message, client, kind, code, market_enabled)
    if ticker is None:
        return
    try:
        if opening:
            await portfolio_store.opening(message.from_user.id, kind, ticker, quantity, cost, currency)
            text = f"Начальный остаток {ticker}: {quantity} шт."
        else:
            trade_id, balance = await portfolio_store.add_trade(
                message.from_user.id, kind, ticker, details, message_id=message.message_id
            )
            text = f"Сделка #{trade_id} сохранена. Остаток {ticker}: {balance} шт."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.exception("Ошибка записи сделки")
        text = STORAGE_ERROR
    await message.answer(text)


@router.message(Command("trade_edit", "trade_remove"))
async def correct_trade(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    args = (command.args or "").split()
    editing = command.command.lower() == "trade_edit"
    try:
        raw_id, *fields = args
        record_id = parse_record_id(raw_id)
        if not editing and fields:
            raise ValueError
        details = parse_trade(fields) if editing else None
    except ValueError:
        await message.answer(TRADE_HELP)
        return
    try:
        trade_id, balance = await portfolio_store.change_trade(message.from_user.id, record_id, details)
        status = "исправлена" if editing else "удалена"
        text = f"Сделка #{trade_id} {status}. Остаток: {balance} шт."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.exception("Ошибка изменения сделки")
        text = STORAGE_ERROR
    await message.answer(text)


def parse_payment(args):
    kind, ticker, day, raw_amount, currency = args
    kind, ticker, currency = kind.lower(), ticker.upper(), currency.upper()
    validate_date(day)
    amount = parse_money(raw_amount)
    if (kind not in {"dividend", "coupon"} or not TICKER_PATTERN.fullmatch(ticker)
            or not re.fullmatch(r"[A-Z]{3}", currency) or amount <= 0):
        raise ValueError
    return kind, ticker, day, format(amount, "f"), currency


@router.message(Command("payment_add", "payment_edit", "payment_remove"))
async def record_payment(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    action = command.command.lower()
    args = (command.args or "").split()
    try:
        if action == "payment_add":
            details = parse_payment(args)
        else:
            raw_id, *fields = args
            payment_id = parse_record_id(raw_id)
            if action == "payment_remove" and fields:
                raise ValueError
            details = parse_payment(fields) if action == "payment_edit" else None
    except ValueError:
        await message.answer(PAYMENT_HELP)
        return
    user_id = message.from_user.id
    try:
        if action == "payment_add":
            payment_id = await portfolio_store.add_payment(
                user_id, details, message_id=message.message_id
            )
            text = f"Выплата #{payment_id} сохранена."
        elif await portfolio_store.change_payment(user_id, payment_id, details):
            status = "исправлена" if action == "payment_edit" else "удалена"
            text = f"Выплата #{payment_id} {status}."
        else:
            text = "Выплата не найдена."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.exception("Ошибка записи выплаты")
        text = STORAGE_ERROR
    await message.answer(text)
