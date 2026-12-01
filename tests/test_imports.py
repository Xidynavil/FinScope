import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Update

from app.imports import COLUMNS, finish_import, parse_csv, prepare_import
from app.main import dp
from app.portfolio import JournalError, PortfolioStore


def content(*rows):
    return (";".join(COLUMNS) + "\n" + "\n".join(rows)).encode("utf-8-sig")


BUY = "broker-account;one;buy;stock;SBER;2026-11-01;10;100;RUB;5;"
SELL = "broker-account;two;sell;stock;SBER;2026-11-02;4;120;RUB;2;"
PAY = "broker-account;three;dividend;stock;SBER;2026-11-03;;;RUB;;30"


class ImportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = PortfolioStore(Path(tmp.name) / "db.sqlite3")
        await self.store.initialize()

    async def test_preview_confirm_replay_and_source(self):
        token, _, added, skipped = await prepare_import(self.store, 1, content(SELL, BUY, PAY, BUY))
        self.assertEqual((added, skipped), (3, 1))
        self.assertEqual(await self.store.positions(1), [])
        with self.assertRaises(JournalError):
            await finish_import(self.store, 2, token, True)
        results = await asyncio.gather(
            finish_import(self.store, 1, token, True),
            finish_import(self.store, 1, token, True), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, JournalError) for result in results), 1)
        self.assertEqual(await self.store.positions(1), [("stock", "SBER", 6)])
        _, trades, payments = await self.store.journal(1)
        self.assertEqual(len(trades), 2)
        self.assertEqual(len(payments), 1)
        token, _, added, skipped = await prepare_import(self.store, 1, content(BUY, SELL, PAY))
        self.assertEqual((added, skipped), (0, 3))
        self.assertEqual(await finish_import(self.store, 1, token, True), (0, 3))
        with self.assertRaises(JournalError):
            await prepare_import(self.store, 1, content(BUY.replace(";100;", ";101;")))
        token, _, _, _ = await prepare_import(self.store, 2, content(BUY))
        await finish_import(self.store, 2, token, True)
        self.assertEqual(await self.store.positions(2), [("stock", "SBER", 10)])

    async def test_cancel_expiry_and_changed_portfolio_rollback(self):
        token, _, _, _ = await prepare_import(self.store, 1, content(BUY))
        await finish_import(self.store, 1, token, False)
        self.assertEqual(await self.store.positions(1), [])
        token, _, _, _ = await prepare_import(self.store, 1, content(BUY))
        await self.store._query("UPDATE import_previews SET created_at = 1")
        with self.assertRaises(JournalError):
            await finish_import(self.store, 1, token, True)
        token, _, _, _ = await prepare_import(self.store, 1, content(BUY, SELL))
        await self.store.add_trade(1, "stock", "SBER", ("2026-11-03", "buy", 1, "99", "RUB", "0"))
        await self.store.add_trade(1, "stock", "SBER", ("2026-11-04", "sell", 1, "99", "RUB", "0"))
        # A backdated edit is validated against the whole timeline at confirmation.
        await self.store.opening(1, "stock", "SBER", 0, None, None)
        extra = "broker-account;bad;sell;stock;SBER;2026-11-05;8;120;RUB;0;"
        with self.assertRaises(JournalError):
            await prepare_import(self.store, 1, content(BUY, SELL, PAY, extra))
        self.assertEqual(len((await self.store.journal(1))[2]), 0)
        await self.store.set_position(1, "stock", "OTHER", 1)
        # Existing manual quantity requires an explicit opening balance.
        other = BUY.replace("SBER", "OTHER")
        with self.assertRaises(JournalError):
            await prepare_import(self.store, 1, content(other))

    async def test_validation(self):
        for payload in (b"bad", content(BUY.replace("2026-11-01", "2026-02-30")),
                        content(BUY.replace(";10;", ";-1;")),
                        content(BUY, BUY.replace(";100;", ";101;")),
                        b"x" * 1_000_001):
            with self.subTest(payload=payload[:40]), self.assertRaises(ValueError):
                parse_csv(payload)

    async def test_recheck_at_confirmation_and_manual_overlap(self):
        token, _, _, _ = await prepare_import(self.store, 1, content(BUY, SELL, PAY))
        await self.store.add_trade(1, "stock", "SBER", ("2026-11-01", "buy", 10, "100.00", "RUB", "5"))
        with self.assertRaises(JournalError):
            await finish_import(self.store, 1, token, True)
        _, trades, payments = await self.store.journal(1)
        self.assertEqual(len(trades), 1)
        self.assertEqual(payments, [])
        self.assertEqual(await self.store._query("SELECT * FROM imported_operations"), [])

    async def test_document_and_callback_routes(self):
        async with Bot("123:test-token") as bot:
            with patch.object(Bot, "__call__", new_callable=AsyncMock) as api:
                async def download(document, destination):
                    destination.write(content(BUY, PAY))
                with patch.object(Bot, "download", side_effect=download):
                    await dp.feed_update(bot, Update.model_validate({
                        "update_id": 1, "message": {"message_id": 1, "date": 1,
                        "from": {"id": 1, "first_name": "Tester", "is_bot": False},
                        "chat": {"id": 1, "type": "private"}, "document": {
                            "file_id": "test", "file_unique_id": "unique", "file_name": "report.csv",
                            "file_size": 300}}}), portfolio_store=self.store)
                preview = api.await_args.args[0]
                self.assertIn("Будет добавлено: 2", preview.text)
                self.assertEqual(await self.store.positions(1), [])
                button = preview.reply_markup.inline_keyboard[0][0]
                await dp.feed_update(bot, Update.model_validate({
                    "update_id": 2, "callback_query": {"id": "test",
                    "from": {"id": 1, "first_name": "Tester", "is_bot": False},
                    "chat_instance": "x", "data": button.callback_data,
                    "message": {"message_id": 2, "date": 1, "chat": {"id": 1, "type": "private"}}}
                }), portfolio_store=self.store)
                self.assertIn("Добавлено: 2", api.await_args.args[0].text)
                self.assertEqual(await self.store.positions(1), [("stock", "SBER", 10)])
