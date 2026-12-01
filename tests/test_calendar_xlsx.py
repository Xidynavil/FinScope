import asyncio
import io
import zipfile
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from aiogram import Bot
from aiogram.types import Update
from app.main import dp

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from app.financial_calendar import CalendarStore, send_reminders
from app.imports import finish_import, parse_csv, prepare_import
from app.xlsx_import import make_template, xlsx_to_csv
from app.portfolio import JournalError
import test_mvp
import unittest


class CalendarXlsxTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_mvp.MVPTests.asyncSetUp
    feed = test_mvp.MVPTests.feed
    assert_text = test_mvp.MVPTests.assert_text
    # Shared integration setup and dispatch helpers, without inheriting existing test methods.
    async def test_xlsx_precision_formulas_and_cross_format_duplicates(self):
        template = make_template()
        operations = parse_csv(xlsx_to_csv(template))
        self.assertEqual(operations[0]["details"][3], "100")
        token, _, added, skipped = await prepare_import(self.store, 1, template, filename="report.xlsx")
        self.assertEqual((added, skipped), (1, 0))
        await finish_import(self.store, 1, token, True)
        _, _, added, skipped = await prepare_import(self.store, 1, xlsx_to_csv(template))
        self.assertEqual((added, skipped), (0, 1))
        # Emulate Excel numeric cells without converting their decimals to binary floats.
        with zipfile.ZipFile(io.BytesIO(template)) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        original = parts["xl/worksheets/sheet1.xml"]
        parts["xl/worksheets/sheet1.xml"] = original.replace(
            b'<c r="H2" t="inlineStr"><is><t>100</t></is></c>',
            b'<c r="H2"><v>100.12345678</v></c>')
        def bundle():
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, data in parts.items():
                    archive.writestr(name, data)
            return buffer.getvalue()
        self.assertEqual(parse_csv(xlsx_to_csv(bundle()))[0]["details"][3], "100.12345678")
        parts["xl/worksheets/sheet1.xml"] = original.replace(
            b'<c r="H2" t="inlineStr"><is><t>100</t></is></c>',
            b'<c r="H2"><f>50+50</f><v>100</v></c>')
        with self.assertRaises(ValueError):
            xlsx_to_csv(bundle())
        with self.assertRaises(ValueError):
            xlsx_to_csv(b"broken")

    async def test_calendar_expected_actual_privacy_and_reminder_restart(self):
        store = CalendarStore(self.path)
        event = await store.add(1, ("coupon", "OFZ", "2026-12-02", "35.40", "RUB"), 101)
        self.assertIsNone(await store.add(1, ("coupon", "OFZ", "2026-12-02", "35.40", "RUB"), 101))
        await self.assert_text("Ожидается: 35,40 RUB", "/calendar 2026-12", market_enabled=False)
        await self.assert_text("Полученных выплат за период нет", "/calendar 2026", market_enabled=False)
        sender = AsyncMock()
        await send_reminders(sender, store, now=datetime(2026, 12, 1, 5, 59, tzinfo=timezone.utc))
        sender.send_message.assert_not_awaited()
        sender.send_message.side_effect = TelegramNetworkError(
            method=SendMessage(chat_id=1, text="test"), message="offline")
        due = datetime(2026, 12, 1, 6, tzinfo=timezone.utc)
        await send_reminders(sender, store, now=due)
        sender.reset_mock(side_effect=True)
        store = CalendarStore(self.path)
        await send_reminders(sender, store, allowed_users=frozenset({2}), now=due)
        sender.send_message.assert_not_awaited()
        await send_reminders(sender, store, now=due)
        await send_reminders(sender, store, now=due)
        sender.send_message.assert_awaited_once()
        self.assertIn("35.40 RUB", sender.send_message.await_args.args[1])
        self.assertFalse(await store.remove(2, event))
        with self.assertRaises(JournalError):
            await store.receive(2, event, "2026-12-02", "34")
        results = await asyncio.gather(
            store.receive(1, event, "2026-12-02", "34"),
            store.receive(1, event, "2026-12-02", "34"), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, JournalError) for result in results), 1)
        self.assertEqual(len((await self.store.journal(1))[2]), 1)
        await self.assert_text("Получено: 34,00 RUB", "/calendar 2026", market_enabled=False)
        await self.assert_text("Ожидаемых событий за период нет", "/calendar 2026-12", market_enabled=False)
        await self.assert_text("Полученных выплат за период нет", "/calendar 2026", user=2, market_enabled=False)

    async def test_calendar_routes(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        tomorrow = (today + timedelta(days=1)).isoformat()
        await self.assert_text("сохранено", f"/event_add dividend SBER {tomorrow} 40 RUB",
                               market_enabled=False)
        await self.assert_text("Сумма", "/event_add coupon BAD 2026-02-30 0 RUB", market_enabled=False)
        await self.assert_text("не найдено", "/event_remove 1", user=2, market_enabled=False)
        await self.assert_text("Получение записано", f"/event_receive 1 {today} 39", market_enabled=False)
        await self.assert_text("уже отмечено", f"/event_receive 1 {today} 39", market_enabled=False)
        await self.assert_text("Получено: 39,00 RUB", f"/calendar {today.year}", market_enabled=False)
        await self.assert_text("Финансовый календарь", callback="menu_calendar", market_enabled=False)
        await self.assert_text("Запланировать", "/calendar 2026-13", market_enabled=False)

    async def test_xlsx_document_route_and_confirmation(self):
        data = make_template()
        async def download(document, destination):
            destination.write(data)
        with patch.object(Bot, "download", side_effect=download):
            await dp.feed_update(self.bot, Update.model_validate({
                "update_id": 400, "message": {
                    "message_id": 400, "date": 1,
                    "chat": {"id": 1, "type": "private"},
                    "from": {"id": 1, "is_bot": False, "first_name": "Tester"},
                    "document": {"file_id": "test", "file_unique_id": "test",
                                 "file_name": "test.xlsx", "file_size": len(data)}
                }
            }), portfolio_store=self.store, market_enabled=False)
        preview = self.api.await_args.args[0]
        self.assertIn("Будет добавлено: 1", preview.text)
        self.assertEqual(await self.store.positions(1), [])
        await self.assert_text("Добавлено: 1",
                               callback=preview.reply_markup.inline_keyboard[0][0].callback_data,
                               market_enabled=False)
        self.assertEqual(await self.store.positions(1), [("stock", "SBER", 10)])
