import asyncio
import logging
import sqlite3
from contextlib import closing
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from app.database import SQLiteStore
from app.portfolio import JournalError


class CalendarStore(SQLiteStore):
    async def initialize(self):
        await self._query("""
            CREATE TABLE IF NOT EXISTS calendar_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('dividend','coupon')),
                ticker TEXT NOT NULL,
                event_date TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                remind_at TEXT NOT NULL,
                reminded INTEGER NOT NULL DEFAULT 0,
                payment_id INTEGER,
                message_id INTEGER,
                UNIQUE(user_id,message_id)
            )
        """)

    async def add(self, user_id: int, details: tuple, message_id: int):
        kind, ticker, day, amount, currency = details
        remind_at = f"{date.fromisoformat(day) - timedelta(days=1)}T06:00:00+00:00"
        rows = await self._query("""
            INSERT INTO calendar_events
            (user_id,kind,ticker,event_date,amount,currency,remind_at,message_id)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,message_id) DO NOTHING RETURNING id
        """, (user_id, kind, ticker, day, amount, currency, remind_at, message_id))
        return rows[0][0] if rows else None

    async def events(self, user_id: int):
        return await self._query("""
            SELECT id,kind,ticker,event_date,amount,currency,payment_id FROM calendar_events
            WHERE user_id=? AND payment_id IS NULL ORDER BY event_date,id
        """, (user_id,))

    async def remove(self, user_id: int, event_id: int) -> bool:
        return bool(await self._query("""
            DELETE FROM calendar_events WHERE user_id=? AND id=? AND payment_id IS NULL RETURNING id
        """, (user_id, event_id)))

    async def receive(self, user_id: int, event_id: int, day: str, amount: str) -> int:
        return await asyncio.to_thread(self._receive, user_id, event_id, day, amount)

    def _receive(self, user_id, event_id, day, amount):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute("""
                SELECT kind,ticker,currency,payment_id FROM calendar_events WHERE user_id=? AND id=?
            """, (user_id, event_id)).fetchone()
            if event is None:
                raise JournalError("Событие не найдено.")
            kind, ticker, currency, payment_id = event
            if payment_id is not None:
                raise JournalError("Событие уже отмечено полученным. Исправить выплату можно в журнале.")
            candidates = db.execute("""
                SELECT amount FROM portfolio_payments
                WHERE user_id=? AND kind=? AND ticker=? AND paid_on=? AND currency=?
            """, (user_id, kind, ticker, day, currency))
            if any(Decimal(row[0]) == Decimal(amount) for row in candidates):
                raise JournalError(
                    "Похожая выплата уже есть в журнале. Проверьте запись. "
                    "Если получение уже учтено, удалите ожидаемое событие."
                )
            payment_id = db.execute("""
                INSERT INTO portfolio_payments (user_id,kind,ticker,paid_on,amount,currency)
                VALUES (?,?,?,?,?,?)
            """, (user_id, kind, ticker, day, amount, currency)).lastrowid
            db.execute("UPDATE calendar_events SET payment_id=? WHERE id=?", (payment_id, event_id))
            return payment_id


async def send_reminders(bot, store: CalendarStore, allowed_users=None, *, now=None) -> int:
    now = now or datetime.now(timezone.utc)
    events = await store._query("""
        SELECT id,user_id,kind,ticker,event_date,amount,currency FROM calendar_events
        WHERE reminded=0 AND payment_id IS NULL AND remind_at<=? ORDER BY remind_at,id
    """, (now.isoformat(),))
    for event_id, user_id, kind, ticker, day, amount, currency in events:
        if allowed_users is not None and user_id not in allowed_users:
            continue
        # Recheck after reading the batch, in case the user removed or received the event.
        active = await store._query("""
            SELECT id FROM calendar_events WHERE id=? AND reminded=0 AND payment_id IS NULL
        """, (event_id,))
        if not active:
            continue
        label = "дивиденды" if kind == "dividend" else "купон"
        try:
            await bot.send_message(user_id, f"Напоминание · {ticker}\n"
                                   f"Ожидаются {label} {day}: {amount} {currency}.\n"
                                   f"Событие #{event_id}. Получение подтвердите через /event_receive.")
        except TelegramRetryAfter as error:
            return max(60, error.retry_after)
        except (TelegramForbiddenError, TelegramBadRequest):
            logging.info("Календарное напоминание #%s недоступно", event_id)
        except TelegramAPIError:
            continue
        await store._query("UPDATE calendar_events SET reminded=1 WHERE id=?", (event_id,))
    return 60


async def monitor_calendar(bot, store: CalendarStore, allowed_users=None):
    while True:
        delay = 60
        try:
            delay = await send_reminders(bot, store, allowed_users)
        except sqlite3.Error:
            logging.exception("Ошибка календаря")
        await asyncio.sleep(delay)
