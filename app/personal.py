import asyncio
import json
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from app.database import SQLiteStore
from app.portfolio import JournalError

# Every table containing personal records is explicitly included. Schema helpers are fixed identifiers.
USER_TABLES = ("positions", "trade_openings", "trades", "portfolio_payments", "recorded_messages",
               "manual_prices", "import_previews", "imported_operations", "calendar_events",
               "price_alerts", "goals", "privacy_confirmations", "miniapp_requests")


class PersonalStore(SQLiteStore):
    async def initialize(self):
        await self._query("""
            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('capital','income')),
                target TEXT NOT NULL, current TEXT NOT NULL, currency TEXT NOT NULL,
                deadline TEXT NOT NULL, title TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                message_id INTEGER, UNIQUE(user_id,message_id)
            )
        """)
        await self._query("""
            CREATE TABLE IF NOT EXISTS privacy_confirmations (
                user_id INTEGER PRIMARY KEY, token TEXT NOT NULL, created_at INTEGER NOT NULL
            )
        """)

    async def goals(self, user_id: int):
        return await self._query("""
            SELECT id,kind,target,current,currency,deadline,title,updated_at
            FROM goals WHERE user_id=? ORDER BY deadline,id
        """, (user_id,))

    async def add_goal(self, user_id: int, details: tuple, message_id: int):
        result = await self._query("""
            INSERT INTO goals (user_id,kind,target,current,currency,deadline,title,message_id)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,message_id) DO NOTHING RETURNING id
        """, (user_id, *details, message_id))
        return result[0][0] if result else None

    async def progress(self, user_id: int, goal_id: int, current: str):
        return bool(await self._query("""
            UPDATE goals SET current=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND id=? RETURNING id
        """, (current, user_id, goal_id)))

    async def remove_goal(self, user_id: int, goal_id: int):
        return bool(await self._query("DELETE FROM goals WHERE user_id=? AND id=? RETURNING id",
                                      (user_id, goal_id)))

    async def export(self, user_id: int) -> bytes:
        return await asyncio.to_thread(self._export, user_id)

    def _export(self, user_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            available = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            data = {}
            for table in USER_TABLES:
                if table in available and table != "privacy_confirmations":
                    data[table] = [dict(row) for row in db.execute(
                        f"SELECT * FROM {table} WHERE user_id=?", (user_id,))]
            result = {"format": "finscope-personal-v1", "exported_at": datetime.now(timezone.utc).isoformat(),
                      "data": data}
            return json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")

    async def deletion_token(self, user_id: int) -> str:
        token = secrets.token_hex(12)
        await self._query("""
            INSERT INTO privacy_confirmations VALUES (?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET token=excluded.token,created_at=excluded.created_at
        """, (user_id, token, int(time.time())))
        return token

    async def delete(self, user_id: int, token: str):
        await asyncio.to_thread(self._delete, user_id, token)

    def _delete(self, user_id, token):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            confirmation = db.execute(
                "SELECT created_at FROM privacy_confirmations WHERE user_id=? AND token=?",
                (user_id, token)).fetchone()
            if confirmation is None or confirmation[0] < time.time() - 600:
                raise JournalError("Подтверждение истекло. Повторите /delete_data.")
            available = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in USER_TABLES:
                if table in available:
                    db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
