import asyncio
import logging
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

import httpx
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from app.bonds import get_bond
from app.database import SQLiteStore
from app.moex import get_stock

LOOKUP = {"stock": get_stock, "bond": get_bond}
DIRECTIONS = {"above": "≥", "below": "≤"}
CHECK_INTERVAL = 60


@dataclass(frozen=True)
class Alert:
    id: int
    user_id: int
    kind: str
    ticker: str
    direction: str
    target: str
    unit: str
    triggered_price: str | None


class AlertStore(SQLiteStore):
    async def initialize(self):
        await self._query("""
            CREATE TABLE IF NOT EXISTS price_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('stock', 'bond')),
                ticker TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('above', 'below')),
                target TEXT NOT NULL,
                unit TEXT NOT NULL,
                triggered_price TEXT,
                UNIQUE (user_id, kind, ticker, direction, target, unit)
            )
        """)

    async def add(self, user_id, kind, ticker, direction, target, unit):
        result = await self._query("""
            INSERT INTO price_alerts (user_id, kind, ticker, direction, target, unit)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING id
        """, (user_id, kind, ticker, direction, target, unit))
        return result[0][0] if result else None

    async def list(self, user_id=None):
        columns = "id, user_id, kind, ticker, direction, target, unit, triggered_price"
        if user_id is None:
            rows = await self._query(f"SELECT {columns} FROM price_alerts ORDER BY id")
        else:
            rows = await self._query(
                f"SELECT {columns} FROM price_alerts WHERE user_id = ? ORDER BY id", (user_id,)
            )
        return [Alert(*row) for row in rows]

    async def trigger(self, alert_id, price):
        return bool(await self._query("""
            UPDATE price_alerts SET triggered_price = ?
            WHERE id = ? AND triggered_price IS NULL RETURNING id
        """, (price, alert_id)))

    async def pending(self, alert_id):
        rows = await self._query(
            "SELECT triggered_price FROM price_alerts WHERE id = ?", (alert_id,)
        )
        return rows[0][0] if rows else None

    async def remove(self, user_id, alert_id):
        return bool(await self._query("""
            DELETE FROM price_alerts WHERE user_id = ? AND id = ? RETURNING id
        """, (user_id, alert_id)))


def price_unit(kind, quote):
    return "%" if kind == "bond" else quote["unit"]


def describe(alert):
    return f"{alert.ticker} {DIRECTIONS[alert.direction]} {alert.target} {alert.unit}"


async def check_alerts(bot, store, client, allowed_users=None):
    alerts = await store.list()
    waiting = defaultdict(list)
    pending = []
    for alert in alerts:
        if allowed_users is not None and alert.user_id not in allowed_users:
            continue
        if alert.triggered_price is None:
            waiting[alert.kind, alert.ticker].append(alert)
        else:
            pending.append(alert)

    for (kind, ticker), rules in waiting.items():
        try:
            quote = await LOOKUP[kind](ticker, client)
        except (httpx.HTTPError, ValueError):
            logging.warning("Не удалось проверить цену %s", ticker)
            continue
        if quote is None or quote["last"] is None:
            continue
        price = quote["last"]
        unit = price_unit(kind, quote)
        for alert in rules:
            target = Decimal(alert.target)
            reached = price >= target if alert.direction == "above" else price <= target
            if unit == alert.unit and reached and await store.trigger(alert.id, format(price, "f")):
                pending.append(alert)

    for alert in pending:
        price = await store.pending(alert.id)
        if price is None:
            continue
        try:
            await bot.send_message(
                alert.user_id,
                f"🔔 {alert.ticker}: {price} {alert.unit}\n"
                f"Условие выполнено: {describe(alert)}\n"
                "Цена последней доступной сделки по данным Московской биржи.",
            )
        except (TelegramForbiddenError, TelegramBadRequest):
            logging.info("Чат недоступен для уведомления #%s", alert.id)
        except TelegramRetryAfter as error:
            return max(CHECK_INTERVAL, error.retry_after)
        except TelegramAPIError:
            logging.warning("Отправка уведомления #%s будет повторена", alert.id)
            continue
        await store.remove(alert.user_id, alert.id)
    return CHECK_INTERVAL


async def monitor_alerts(bot, store, client, allowed_users=None):
    while True:
        delay = CHECK_INTERVAL
        try:
            delay = await check_alerts(bot, store, client, allowed_users)
        except sqlite3.Error:
            logging.exception("Ошибка базы данных при проверке уведомлений")
        await asyncio.sleep(delay)
