import asyncio
import sqlite3
from contextlib import closing

from app.database import SQLiteStore


class JournalError(ValueError):
    pass


class PortfolioStore(SQLiteStore):
    async def initialize(self):
        await self._query("""
            CREATE TABLE IF NOT EXISTS positions (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('stock', 'bond')),
                ticker TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                PRIMARY KEY (user_id, kind, ticker)
            )
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS trade_openings (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ticker TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                unit_cost TEXT,
                currency TEXT,
                PRIMARY KEY (user_id, kind, ticker)
            )
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ticker TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                price TEXT NOT NULL,
                currency TEXT NOT NULL,
                fee TEXT NOT NULL
            )
        """)
        await self._query("""
            CREATE INDEX IF NOT EXISTS trades_position ON trades
            (user_id, kind, ticker, trade_date, id)
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS portfolio_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('dividend', 'coupon')),
                ticker TEXT NOT NULL,
                paid_on TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL
            )
        """)
        await self._query("""
            CREATE INDEX IF NOT EXISTS portfolio_payments_user_date ON portfolio_payments
            (user_id, paid_on DESC, id DESC)
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS recorded_messages (
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, message_id)
            )
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS manual_prices (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ticker TEXT NOT NULL,
                price TEXT NOT NULL,
                currency TEXT NOT NULL,
                price_date TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, kind, ticker)
            )
        """)

        await self.initialize_imports()
        from app.financial_calendar import CalendarStore
        await CalendarStore(self.path).initialize()
        from app.personal import PersonalStore
        await PersonalStore(self.path).initialize()
        await self._query("""
            CREATE TABLE IF NOT EXISTS miniapp_requests (
                user_id INTEGER NOT NULL,
                request_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                trade_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, request_id)
            )
        """)

    async def initialize_imports(self):
        await self._query("""
            CREATE TABLE IF NOT EXISTS import_previews (
                token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, payload TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS imported_operations (
                user_id INTEGER NOT NULL, source TEXT NOT NULL, operation_id TEXT NOT NULL,
                payload TEXT NOT NULL, imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, source, operation_id)
            )
        """)

    async def positions(self, user_id: int):
        return await self._query("""
            SELECT kind, ticker, quantity FROM positions
            WHERE user_id = ? ORDER BY kind, ticker
        """, (user_id,))

    async def set_position(self, user_id: int, kind: str, ticker: str, quantity: int):
        key = (user_id, kind, ticker)
        updated = await self._query("""
            INSERT INTO positions (user_id, kind, ticker, quantity)
            SELECT ?, ?, ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM trade_openings WHERE user_id = ? AND kind = ? AND ticker = ?
            )
            ON CONFLICT (user_id, kind, ticker) DO UPDATE SET quantity = excluded.quantity
            RETURNING ticker
        """, (*key, quantity, *key))
        if not updated:
            raise JournalError("Количество этой позиции определяется журналом сделок.")

    async def remove_position(self, user_id: int, kind: str, ticker: str):
        key = (user_id, kind, ticker)
        return await asyncio.to_thread(self._remove_position, key)

    def _remove_position(self, key):
        with self._transaction() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._opening(db, key) is not None:
                raise JournalError("Количество этой позиции определяется журналом сделок.")
            return bool(db.execute(
                "DELETE FROM positions WHERE user_id = ? AND kind = ? AND ticker = ?", key
            ).rowcount)

    async def opening(self, user_id, kind, ticker, quantity, unit_cost, currency):
        await asyncio.to_thread(
            self._write_trade, (user_id, kind, ticker), "opening", (quantity, unit_cost, currency)
        )

    async def add_trade(self, user_id, kind, ticker, details, *, message_id=None):
        return await asyncio.to_thread(
            self._write_trade, (user_id, kind, ticker), "add", details, message_id
        )

    async def change_trade(self, user_id, trade_id, details=None):
        return await asyncio.to_thread(self._write_trade, (user_id, trade_id), "change", details)

    async def journal(self, user_id):
        return await asyncio.to_thread(self._journal, user_id)

    async def dashboard_data(self, user_id: int):
        return await asyncio.to_thread(self._journal, user_id, include_portfolio=True)

    async def set_manual_price(self, user_id: int, kind: str, ticker: str,
                               price: str, currency: str, price_date: str) -> bool:
        key = (user_id, kind, ticker)
        rows = await self._query("""
            INSERT INTO manual_prices (user_id, kind, ticker, price, currency, price_date)
            SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (
                SELECT 1 FROM positions WHERE user_id = ? AND kind = ? AND ticker = ?
            )
            ON CONFLICT (user_id, kind, ticker) DO UPDATE SET price = excluded.price,
                currency = excluded.currency, price_date = excluded.price_date,
                updated_at = CURRENT_TIMESTAMP
            RETURNING ticker
        """, (*key, price, currency, price_date, *key))
        return bool(rows)

    async def remove_manual_price(self, user_id: int, kind: str, ticker: str) -> bool:
        return bool(await self._query("""
            DELETE FROM manual_prices WHERE user_id = ? AND kind = ? AND ticker = ?
            RETURNING ticker
        """, (user_id, kind, ticker)))

    async def add_payment(self, user_id, details, *, message_id=None):
        return await asyncio.to_thread(self._add_payment, user_id, details, message_id)

    def _add_payment(self, user_id, details, message_id):
        with self._transaction() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._record_message(db, user_id, message_id)
            return db.execute("""
                INSERT INTO portfolio_payments (user_id, kind, ticker, paid_on, amount, currency)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (user_id, *details)).lastrowid

    async def change_payment(self, user_id, payment_id, details=None):
        key = (user_id, payment_id)
        if details is None:
            rows = await self._query(
                "DELETE FROM portfolio_payments WHERE user_id = ? AND id = ? RETURNING id", key
            )
        else:
            rows = await self._query("""
                UPDATE portfolio_payments SET kind = ?, ticker = ?, paid_on = ?, amount = ?, currency = ?
                WHERE user_id = ? AND id = ? RETURNING id
            """, (*details, *key))
        return bool(rows)

    def _journal(self, user_id, *, include_portfolio=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN")
            openings = db.execute("""
                SELECT kind, ticker, quantity, unit_cost, currency FROM trade_openings
                WHERE user_id = ? AND quantity > 0 ORDER BY kind, ticker
            """, (user_id,)).fetchall()
            trades = db.execute("""
                SELECT id, trade_date, side, ticker, quantity, price, currency, fee, kind FROM trades
                WHERE user_id = ? ORDER BY trade_date DESC, id DESC
            """, (user_id,)).fetchall()
            payments = db.execute("""
                SELECT id, kind, ticker, paid_on, amount, currency FROM portfolio_payments
                WHERE user_id = ? ORDER BY paid_on DESC, id DESC
            """, (user_id,)).fetchall()
            if include_portfolio:
                positions = db.execute("""
                    SELECT kind, ticker, quantity FROM positions WHERE user_id = ? ORDER BY kind, ticker
                """, (user_id,)).fetchall()
                prices = db.execute("""
                    SELECT kind, ticker, price, currency, price_date, updated_at
                    FROM manual_prices WHERE user_id = ?
                """, (user_id,)).fetchall()
                return openings, trades, payments, positions, prices
            return openings, trades, payments

    def _transaction(self):
        db = sqlite3.connect(self.path, isolation_level="IMMEDIATE")
        return closing(db)

    def _opening(self, db, key):
        return db.execute("""
            SELECT quantity FROM trade_openings WHERE user_id = ? AND kind = ? AND ticker = ?
        """, key).fetchone()

    @staticmethod
    def _record_message(db, user_id, message_id):
        if message_id is None:
            return
        inserted = db.execute("""
            INSERT INTO recorded_messages (user_id, message_id) VALUES (?, ?)
            ON CONFLICT DO NOTHING
        """, (user_id, message_id))
        if inserted.rowcount == 0:
            raise JournalError("Это сообщение уже обработано.")

    def _write_trade(self, key, action, details, message_id=None):
        with self._transaction() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._record_message(db, key[0], message_id)
            return self._apply_trade(db, key, action, details)

    def _apply_trade(self, db, key, action, details):
        trade_id = None
        if action == "change":
            user_id, trade_id = key
            instrument = db.execute(
                "SELECT kind, ticker FROM trades WHERE user_id = ? AND id = ?", key
            ).fetchone()
            if instrument is None:
                raise JournalError("Сделка не найдена.")
            key = (user_id, *instrument)
            if details is None:
                db.execute("DELETE FROM trades WHERE user_id = ? AND id = ?", (user_id, trade_id))
            else:
                db.execute("""
                    UPDATE trades SET trade_date = ?, side = ?, quantity = ?, price = ?,
                        currency = ?, fee = ? WHERE user_id = ? AND id = ?
                """, (*details, user_id, trade_id))
        elif action == "opening":
            db.execute("""
                INSERT INTO trade_openings VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (user_id, kind, ticker) DO UPDATE SET quantity = excluded.quantity,
                    unit_cost = excluded.unit_cost, currency = excluded.currency
            """, (*key, *details))
        else:
            if self._opening(db, key) is None:
                if db.execute(
                    "SELECT 1 FROM positions WHERE user_id = ? AND kind = ? AND ticker = ?", key
                ).fetchone():
                    raise JournalError("Сначала перенесите существующую позицию через /trade_open.")
                db.execute("INSERT INTO trade_openings VALUES (?, ?, ?, 0, NULL, NULL)", key)
            trade_id = db.execute("""
                INSERT INTO trades (user_id, kind, ticker, trade_date, side, quantity, price, currency, fee)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*key, *details)).lastrowid

        quantity = self._sync_position(db, key)
        return trade_id, quantity

    def _sync_position(self, db, key):
        quantity, = self._opening(db, key)
        for trade_id, side, size in db.execute("""
            SELECT id, side, quantity FROM trades
            WHERE user_id = ? AND kind = ? AND ticker = ? ORDER BY trade_date, id
        """, key):
            quantity += size if side == "buy" else -size
            if quantity < 0:
                raise JournalError(f"Для продажи в сделке #{trade_id} недостаточно бумаг.")
            if quantity >= 2**63:
                raise JournalError("Превышен допустимый остаток бумаг.")
        if quantity:
            db.execute("""
                INSERT INTO positions VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, kind, ticker) DO UPDATE SET quantity = excluded.quantity
            """, (*key, quantity))
        else:
            db.execute("DELETE FROM positions WHERE user_id = ? AND kind = ? AND ticker = ?", key)
        return quantity
