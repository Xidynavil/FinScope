import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path


class SQLiteStore:
    def __init__(self, path: Path):
        self.path = path

    async def _query(self, sql, params=()):
        return await asyncio.to_thread(self._execute, sql, params)

    def _execute(self, sql, params):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            return connection.execute(sql, params).fetchall()
