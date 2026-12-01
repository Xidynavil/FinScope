import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import Update

from app.access import AccessMiddleware, allowed_users
from app.alerts import AlertStore, check_alerts
from app.main import BOND_PROMPT, dp
from app.moex import get_stock
from app.portfolio import JournalError, PortfolioStore
from app.profit import average_cost, journal_results, open_profit


def table(**row):
    return {"columns": list(row), "data": [list(row.values())]}


def market(request):
    path = request.url.path
    if path.endswith("/securities.json"):
        if request.url.params["q"].upper() == "SBER":
            row = table(secid="SBER", shortname="Сбербанк", is_traded=1, primary_boardid="TQBR")
        else:
            row = table(secid="SU26238RMFS4", isin="RU000A1038V6", is_traded=1, primary_boardid="TQOB")
        return httpx.Response(200, json={"securities": row})
    if path.endswith("/SBER.json"):
        return httpx.Response(200, json={
            "securities": table(SECID="SBER", SHORTNAME="Сбербанк", PREVPRICE=119, CURRENCYID="SUR"),
            "marketdata": table(LAST=120),
        })
    if path.endswith("/SU26238RMFS4.json"):
        return httpx.Response(200, json={
            "securities": table(SECID="SU26238RMFS4", SHORTNAME="ОФЗ", PREVPRICE=49,
                                FACEVALUE=1000, CURRENCYID="SUR", FACEUNIT="SUR",
                                ACCRUEDINT=20, ISIN="RU000A1038V6", MATDATE="2041-05-15"),
            "marketdata": table(LAST=50, YIELD=10),
        })
    return httpx.Response(503)


class MVPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite3"
        self.store = PortfolioStore(self.path)
        await self.store.initialize()
        self.alerts = AlertStore(self.path)
        await self.alerts.initialize()
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(market))
        self.addAsyncCleanup(self.client.aclose)
        self.bot = Bot("123:test-token")
        self.addAsyncCleanup(self.bot.session.close)
        self.api = self.enterContext(patch.object(Bot, "__call__", new_callable=AsyncMock))
        self.message_id = 0

    async def feed(self, text="", *, callback=None, user=1, message_id=None, group=False, market_enabled=True):
        self.api.reset_mock()
        self.message_id += 1
        person = {"id": user, "is_bot": False, "first_name": "Tester"}
        message = {"message_id": message_id or self.message_id, "date": 1, "text": text,
                   "chat": {"id": -1 if group else user, "type": "group" if group else "private"},
                   "from": person}
        data = {"message": message}
        if callback:
            data = {"callback_query": {"id": "cb", "from": person, "chat_instance": "chat",
                                       "data": callback, "message": message}}
        await dp.feed_update(self.bot, Update.model_validate({"update_id": self.message_id, **data}),
                             client=self.client, portfolio_store=self.store, alert_store=self.alerts,
                             market_enabled=market_enabled)
        return [call.args[0] for call in self.api.await_args_list]

    async def assert_text(self, expected, *args, **kwargs):
        methods = await self.feed(*args, **kwargs)
        self.assertIn(expected, methods[-1].text)
        return methods[-1]

    async def test_telegram_dispatch_restart_and_notification(self):
        await self.assert_text("FinScope", "/start")
        await self.assert_text("Акции", callback="menu_stocks")
        search = await self.assert_text("Найденные акции", "/search SBER")
        self.assertEqual(search.reply_markup.inline_keyboard[0][0].callback_data, "stock_SBER")
        await self.assert_text("120.00 ₽", callback="stock_SBER")
        await self.assert_text(BOND_PROMPT, callback="menu_bonds")
        card = await self.assert_text("2041-05-15", "/bond RU000A1038V6")
        self.assertIn("Чистая цена за бумагу: 500.00 RUB", card.text)
        self.assertIn("Цена с НКД за бумагу: 520.00 RUB", card.text)
        await self.assert_text("Портфель пуст", callback="menu_portfolio")
        await self.assert_text("8 шт.", "/portfolio_set stock SBER 8", user=2)
        await self.assert_text("10 шт.", "/trade_add stock SBER 2026-11-10 buy 10 100 RUB 10", message_id=100)
        await self.assert_text("уже обработано", "/trade_add stock SBER 2026-11-10 buy 10 100 RUB 10", message_id=100)
        await self.assert_text("15 шт.", "/trade_add stock SBER 2026-11-11 buy 5 110 RUB 5")
        await self.assert_text("104.33 RUB/шт.", callback="portfolio_profit")
        await self.assert_text("11 шт.", "/trade_add stock SBER 2026-11-12 sell 4 120 RUB 4")
        await self.assert_text("недостаточно", "/trade_edit 3 2026-11-12 sell 16 120 RUB 4")
        await self.assert_text("продажа", callback="trade_history")
        await self.assert_text("Выплата #1", "/payment_add dividend SBER 2026-11-13 50 RUB", message_id=101)
        await self.assert_text("уже обработано", "/payment_add dividend SBER 2026-11-13 50 RUB", message_id=101)
        await self.assert_text("не найдена", "/payment_remove 1", user=2)
        report = await self.assert_text("+281.00 RUB", callback="portfolio_profit")
        for expected in ("+72.00 RUB", "+159.00 RUB", "+50.00 RUB", "105.55 RUB/шт."):
            self.assertIn(expected, report.text)
        await self.assert_text("1,320.00 RUB", callback="portfolio_value")
        await self.assert_text("Портфель пуст", "/portfolio", user=3)
        self.assertEqual(await self.feed("/trades", group=True), [])

        await self.assert_text("#1", "/alert_add stock SBER above 120")
        await self.assert_text("существует", "/alert_add stock SBER above 120.00")
        await self.assert_text("#3", "/alert_add stock SBER above 130")
        await self.assert_text("не найдено", "/alert_remove 3", user=2)
        sender = AsyncMock()
        sender.send_message.side_effect = TelegramNetworkError(
            method=SendMessage(chat_id=1, text="test"), message="offline"
        )
        with self.assertLogs(level="WARNING"):
            await check_alerts(sender, self.alerts, self.client)
        self.assertEqual(await self.alerts.pending(1), "120")

        self.store = PortfolioStore(self.path)
        self.alerts = AlertStore(self.path)
        await self.store.initialize()
        await self.alerts.initialize()
        sender.reset_mock(side_effect=True)
        await check_alerts(sender, self.alerts, self.client)
        await check_alerts(sender, self.alerts, self.client)
        sender.send_message.assert_awaited_once()
        self.assertIn("120 RUB", sender.send_message.await_args.args[1])
        await self.assert_text("удалено", "/alert_remove 3")
        await self.assert_text("11 шт.", "/portfolio")
        await self.assert_text("Выплата #1", "/trades")

    async def test_concurrent_replay_and_rollback(self):
        details = ("2026-11-10", "buy", 2, "100", "RUB", "1")
        results = await asyncio.gather(*(
            self.store.add_trade(1, "stock", "SBER", details, message_id=1) for _ in range(2)
        ), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, JournalError) for result in results), 1)
        self.assertEqual(await self.store.positions(1), [("stock", "SBER", 2)])
        with self.assertRaises(JournalError):
            await self.store.add_trade(1, "stock", "SBER",
                ("2026-11-11", "sell", 3, "100", "RUB", "0"), message_id=2)
        await self.store.add_trade(1, "stock", "SBER",
            ("2026-11-11", "sell", 2, "100", "RUB", "0"), message_id=2)
        self.assertEqual(await self.store.positions(1), [])
        await self.assert_text("положительное", "/portfolio_set stock SBER -1")
        await self.assert_text("Указывайте", "/payment_add dividend SBER 2026-02-30 0 RUB")

    async def test_manual_mode_without_market_requests(self):
        await self.alerts.add(1, "stock", "SBER", "above", "1", "RUB")
        with patch.object(self.client, "send", new_callable=AsyncMock) as market_send:
            menu = await self.assert_text("FinScope", "/start", market_enabled=False)
            self.assertEqual(
                [button.callback_data for row in menu.reply_markup.inline_keyboard for button in row],
                ["new_trade", "new_payment", "new_goal", "new_opening", "new_event", "new_calculator",
                 "menu_dashboard", "menu_analytics", "menu_portfolio", "menu_manual_price", "menu_import",
                 "menu_calendar", "menu_bond_calc", "menu_goals", "manage_goal_list_0", "menu_privacy"],
            )
            for command in ("/stock SBER", "/search SBER", "/bond RU000A1038V6",
                            "/alerts", "/alert_add stock SBER above 1"):
                await self.assert_text("отключены", command, market_enabled=False)
            for button in ("menu_alerts", "stock_SBER", "menu_bonds", "portfolio_value"):
                await self.assert_text("отключ", callback=button, market_enabled=False)
            await self.assert_text("5 шт.", "/portfolio_set bond LOCAL-BOND 5", market_enabled=False)
            await self.assert_text("5 шт.", "/trade_open bond LOCAL-BOND 5 100 RUB", market_enabled=False)
            await self.assert_text("4 шт.", "/trade_add bond LOCAL-BOND 2026-11-16 sell 1 110 RUB 1",
                                   market_enabled=False)
            await self.assert_text("сохранена", "/payment_add coupon LOCAL-BOND 2026-11-17 3 RUB",
                                   market_enabled=False)
            report = await self.assert_text("+12.00 RUB", callback="portfolio_profit", market_enabled=False)
            self.assertIn("Итог по продажам и выплатам", report.text)
            self.assertIn("Рыночная оценка отключена", report.text)
            self.assertEqual(await self.store.positions(1), [("bond", "LOCAL-BOND", 4)])
            self.assertEqual(len(await self.alerts.list(1)), 1)
            market_send.assert_not_awaited()

    async def test_legacy_database_migration(self):
        legacy = self.path.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("CREATE TABLE positions (user_id INTEGER, kind TEXT, ticker TEXT, quantity INTEGER,"
                       " PRIMARY KEY(user_id,kind,ticker))")
            db.execute("INSERT INTO positions VALUES (1, 'stock', 'SBER', 9)")
        store = PortfolioStore(legacy)
        for _ in range(2):
            await store.initialize()
        self.assertEqual(await store.positions(1), [("stock", "SBER", 9)])
        self.assertEqual(await store.journal(1), ([], [], []))

    async def test_moex_precision_invalid_data_and_fallback(self):
        cases = [
            ('{"securities":{"columns":["PREVPRICE"],"data":[[12.1234567890123456789]]},'
             '"marketdata":{"columns":["LAST"],"data":[[0]]}}', Decimal("12.1234567890123456789")),
            ('{"securities":{"columns":["PREVPRICE"],"data":[[-1]]}}', None),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, text=body)
                )) as client:
                    quote = await get_stock("SBER", client)
                    self.assertEqual(quote["price"], expected)
                    self.assertIsNone(quote["last"])
        for malformed in ([], {"securities": None}, {"securities": {"columns":["LAST"],"data":[[]]}}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=malformed)
            )) as client:
                with self.assertRaises(ValueError):
                    await get_stock("SBER", client)
        with self.assertLogs(level="ERROR"):
            await self.assert_text("Не удалось получить данные", "/stock FAILED")

    async def test_bond_and_missing_cost(self):
        openings = [("bond", "OFZ", 2, "510", "RUB"), ("stock", "UNKNOWN", 2, None, None)]
        trades = [(1, "2026-11-17", "sell", "UNKNOWN", 1, "120", "RUB", "2", "stock")]
        results = journal_results(openings, trades)
        bond = results["bond", "OFZ"]
        quote = dict(price=Decimal(50), face_unit="RUB", face_value=Decimal(1000),
                     accrued_interest=Decimal(20), settlement_unit="RUB")
        self.assertEqual(average_cost(bond.lots), (Decimal(510), "RUB"))
        self.assertEqual(open_profit("bond", bond.lots, quote), ((Decimal(20), "RUB"), None))
        quote["settlement_unit"] = "USD"
        self.assertIsNone(open_profit("bond", bond.lots, quote)[0])
        self.assertIsNone(open_profit("bond", bond.lots, None)[0])
        unknown = results["stock", "UNKNOWN"]
        self.assertEqual(unknown.skipped_sales, 1)
        self.assertIsNone(average_cost(unknown.lots))

    async def test_access_limits(self):
        middleware = AccessMiddleware(allowed_users("1"))
        handler = AsyncMock()
        from aiogram.types import Message
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            def event(user):
                return Message.model_validate({"message_id":1,"date":1,"text":"/start",
                    "chat":{"id":user,"type":"private"},
                    "from":{"id":user,"is_bot":False,"first_name":"Tester"}})
            await middleware(handler, event(2), {})
            answer.assert_awaited_once()
            with patch("app.access.monotonic", return_value=100):
                for _ in range(9):
                    await middleware(handler, event(1), {})
            self.assertEqual(handler.await_count, 8)
            with patch("app.access.monotonic", return_value=110):
                await middleware(handler, event(1), {})
            self.assertEqual(handler.await_count, 9)

    async def test_personal_dashboard_and_analytics(self):
        await self.store.add_trade(1, "stock", "SBER", ("2025-12-01", "buy", 10, "100", "RUB", "10"))
        await self.store.add_trade(1, "stock", "SBER", ("2026-01-02", "sell", 4, "120", "RUB", "4"))
        await self.store.add_trade(1, "bond", "LOSS", ("2025-12-07", "buy", 1, "500", "RUB", "0"))
        await self.store.add_trade(1, "bond", "LOSS", ("2025-12-08", "sell", 1, "475", "RUB", "0"))
        await self.store.opening(1, "bond", "OFZ", 2, "510", "RUB")
        await self.store.set_position(1, "stock", "UNKNOWN", 1)
        await self.store.add_payment(1, ("dividend", "SBER", "2026-02-01", "50", "RUB"))
        await self.store.add_payment(1, ("coupon", "OFZ", "2026-02-02", "5", "USD"))

        with patch.object(self.client, "send", new_callable=AsyncMock) as market_send:
            await self.assert_text("1 626,00", "/start", market_enabled=False)
            await self.assert_text("не найдена", "/price_set stock UNKNOWN 2026-02-01 22 USD",
                                   user=2, market_enabled=False)
            await self.assert_text("сохранена", "/price_set stock SBER 2026-02-03 125 RUB",
                                   market_enabled=False)
            await self.assert_text("сохранена", "/price_set stock UNKNOWN 2026-02-01 22 USD",
                                   market_enabled=False)
            self.store = PortfolioStore(self.path)
            dashboard = await self.assert_text("Оценено 2 из 3", callback="menu_dashboard",
                                               market_enabled=False)
            for expected in ("Итог по продажам и выплатам  +97,00", "Уплаченные комиссии  14,00",
                             "Оценка по введённым ценам  750,00", "Нереализованный результат  +144,00",
                             "Самая ранняя дата использованной цены  2026-02-01",
                             "Без полной себестоимости  1", "Купоны  5,00"):
                self.assertIn(expected, dashboard.text)
            self.assertEqual(dashboard.text.count(" · Покупка") + dashboard.text.count(" · Продажа")
                             + dashboard.text.count(" · Дивиденды ·") + dashboard.text.count(" · Купон ·"), 5)
            analytics = await self.assert_text("Наибольшие убытки", callback="menu_analytics",
                                               market_enabled=False)
            for expected in ("2025-12  ←", "2026-01  →", "+72,00", "-25,00", "37,27%", "62,73%",
                             "2026  +122,00", "2026  +5,00"):
                self.assertIn(expected, analytics.text)
            await self.assert_text("Добавьте сделки", "/analytics", user=2, market_enabled=False)
            await self.assert_text("удалена", "/price_remove stock SBER", market_enabled=False)
            await self.assert_text("Оценено 1 из 3", "/dashboard", market_enabled=False)
            market_send.assert_not_awaited()
