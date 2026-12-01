import asyncio
import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import test_mvp
from app.personal import PersonalStore
from app.planning import bond_scenario, required_monthly
from app.portfolio import JournalError, PortfolioStore
from scripts.backup import backup


class PlanningPrivacyTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_mvp.MVPTests.asyncSetUp
    feed = test_mvp.MVPTests.feed
    assert_text = test_mvp.MVPTests.assert_text

    async def test_bond_known_values_and_actual_dates(self):
        result = bond_scenario(D(1000), D(100), D(0), D(100), 1,
                               date(2026, 1, 1), date(2027, 1, 1), D(0), [date(2027, 1, 1)])
        self.assertAlmostEqual(result["yield_rate"], D("0.10"), places=20)
        self.assertEqual(result["profit"], D(100))
        self.assertEqual(result["flows"], [(date(2027, 1, 1), D(1100))])
        zero = bond_scenario(D(1000), D(90), D(0), D(0), 1,
                             date(2026, 1, 1), date(2027, 1, 1), D(0), [])
        self.assertAlmostEqual(zero["yield_rate"], D(1) / 9, places=20)
        with_fee = bond_scenario(D(1000), D(95), D(12), D(40), 2,
            date(2026, 11, 19), date(2027, 11, 19), D(1),
            [date(2027, 5, 19), date(2027, 11, 19)])
        self.assertEqual(with_fee["cost"], D(963))
        self.assertEqual(with_fee["coupons"], D(80))
        self.assertEqual(with_fee["profit"], D(117))
        for dates in ([date(2026, 1, 1)], [date(2027, 1, 1)] * 2):
            with self.assertRaises(ValueError):
                bond_scenario(D(1000), D(100), D(0), D(100), 1,
                              date(2026, 1, 1), date(2027, 1, 1), D(0), dates)
        await self.assert_text("10,00%", "/bond_calc 1000 100 0 100 1 2026-01-01 2027-01-01 0 RUB 2027-01-01",
                               market_enabled=False)
        await self.assert_text("Цена 97%", "/bond_compare 1000 95|97 12 40 2 2026-11-19 2027-11-19 1 RUB 2027-05-19,2027-11-19",
                               market_enabled=False)

    async def test_goals_and_scenarios(self):
        self.assertEqual(required_monthly(D(120000), D(0), D(0), 12), D(10000))
        self.assertAlmostEqual(required_monthly(D(1210), D(1000), D(".21"), 12), D(0), places=20)
        self.assertEqual(required_monthly(D(100), D(1000), D(0), 12), D(0))
        self.assertGreater(required_monthly(D(120000), D(0), D("-.1"), 12), D(10000))
        with self.assertRaises(ValueError):
            required_monthly(D(100), D(0), D(-1), 12)
        with patch("app.planning_handlers.today", return_value=date(2026, 11, 19)):
            await self.assert_text("Цель #1", "/goal_add capital 120000 0 RUB 2027-11-19 Мой капитал",
                                   market_enabled=False)
            await self.assert_text("10 000,00 RUB", "/goal_plan 1 0", market_enabled=False)
            await self.assert_text("не найдена", "/goal_progress 1 50000", user=2, market_enabled=False)
            await self.assert_text("обновлён", "/goal_progress 1 12000", market_enabled=False)
            await self.assert_text("10,00%", callback="menu_goals", market_enabled=False)
            await self.assert_text("Цель #2", "/goal_add income 6000 0 RUB 2027-11-19 Купоны",
                                   market_enabled=False)
            await self.assert_text("10 000,00 RUB", "/goal_plan 2 0 5", market_enabled=False)
            await self.assert_text("удалена", "/goal_remove 2", market_enabled=False)

    async def test_export_delete_and_restore(self):
        await self.store.set_position(1, "stock", "SBER", 3)
        await self.store.set_position(2, "stock", "OTHER", 5)
        personal = PersonalStore(self.path)
        await personal.add_goal(1, ("capital", "1000", "10", "RUB", "2028-01-01", "test"), 42)
        exported = json.loads(await personal.export(1))
        self.assertEqual(exported["data"]["positions"][0]["ticker"], "SBER")
        self.assertNotIn("OTHER", json.dumps(exported))
        # Restore into a separate file and verify data before deleting the test user.
        destination = self.path.with_name("backup.sqlite3")
        await asyncio.to_thread(backup, self.path, destination)
        restored = self.path.with_name("restored.sqlite3")
        await asyncio.to_thread(backup, destination, restored)
        self.assertEqual(await PortfolioStore(restored).positions(1), [("stock", "SBER", 3)])
        with self.assertRaises(FileExistsError):
            await asyncio.to_thread(backup, self.path, destination)
        token = await personal.deletion_token(1)
        with self.assertRaises(JournalError):
            await personal.delete(2, token)
        await personal.delete(1, token)
        with self.assertRaises(JournalError):
            await personal.delete(1, token)
        self.assertEqual(await self.store.positions(1), [])
        self.assertEqual(await personal.goals(1), [])
        self.assertEqual(await self.store.positions(2), [("stock", "OTHER", 5)])
        confirmation = await self.assert_text("Удалить портфель", "/delete_data", market_enabled=False)
        cancel = confirmation.reply_markup.inline_keyboard[0][1].callback_data
        await self.assert_text("отменено", callback=cancel, market_enabled=False)
        confirmation = await self.assert_text("Удалить портфель", "/delete_data", user=2, market_enabled=False)
        delete = confirmation.reply_markup.inline_keyboard[0][0].callback_data
        await self.assert_text("удалены", callback=delete, user=2, market_enabled=False)
        self.assertEqual(await self.store.positions(2), [])
        result = await self.feed("/export_data", market_enabled=False)
        self.assertEqual(result[-1].document.filename, "finscope-personal.json")
