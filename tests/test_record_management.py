import unittest
from datetime import timedelta
import test_mvp
import test_dialogs
from app.main import dp
from app.personal import PersonalStore
from app.financial_calendar import CalendarStore
from app.planning_handlers import today


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_mvp.MVPTests.asyncSetUp
    feed = test_mvp.MVPTests.feed
    assert_text = test_mvp.MVPTests.assert_text
    choose = test_dialogs.DialogTests.choose
    asyncTearDown = test_dialogs.DialogTests.asyncTearDown

    async def complete_trade(self, size):
        await self.choose("stock")
        await self.choose("buy")
        await self.feed("SBER", market_enabled=False)
        await self.choose("today")
        await self.feed(str(size), market_enabled=False)
        await self.feed("100", market_enabled=False)
        await self.choose("RUB")
        await self.choose("0")
        return await self.choose("save")

    async def test_manage_trade_payment_goal_and_delete(self):
        await self.feed(callback="new_trade", market_enabled=False)
        await self.complete_trade(10)
        await self.assert_text("Выберите", callback="manage_trade_list_0", market_enabled=False)
        await self.assert_text("SBER", callback="manage_trade_open_1", market_enabled=False)
        await self.feed(callback="manage_trade_edit_1", market_enabled=False)
        for _ in range(4):
            await self.choose("keep")
        await self.feed("12", market_enabled=False)
        for _ in range(3):
            await self.choose("keep")
        result = await self.choose("save")
        self.assertIn("исправлена", result[-1].text)
        self.assertEqual(await self.store.positions(1), [("stock", "SBER", 12)])
        await self.assert_text("не найдена", callback="manage_trade_open_1", user=2, market_enabled=False)
        confirm = await self.assert_text("Удалить", callback="manage_trade_delete_1", market_enabled=False)
        action = confirm.reply_markup.inline_keyboard[0][0].callback_data
        await self.assert_text("удалена", callback=action, market_enabled=False)
        self.assertEqual(await self.store.positions(1), [])

        payment_id = await self.store.add_payment(1, ("dividend", "SBER", today().isoformat(), "5", "RUB"))
        await self.feed(callback=f"manage_payment_edit_{payment_id}", market_enabled=False)
        await self.choose("dividend")
        await self.feed("SBER", market_enabled=False)
        await self.choose("today")
        await self.feed("6", market_enabled=False)
        await self.choose("RUB")
        await self.choose("save")
        self.assertEqual((await self.store.journal(1))[2][0][4], "6")

        goal_id = await PersonalStore(self.path).add_goal(1, ("capital", "1000", "0", "RUB", "2099-01-01", "A"), 1000)
        await self.feed(callback=f"manage_goal_edit_{goal_id}", market_enabled=False)
        await self.choose("capital")
        for text in ("B", "2000", "10"):
            await self.feed(text, market_enabled=False)
        await self.choose("RUB")
        await self.feed("01.01.2099", market_enabled=False)
        await self.choose("save")
        goal = (await PersonalStore(self.path).goals(1))[0]
        self.assertEqual((goal[2], goal[6]), ("2000", "B"))

    async def test_opening_calendar_and_calculator_forms(self):
        await self.feed(callback="new_opening", market_enabled=False)
        await self.choose("bond")
        for text in ("OFZ", "3", "510"):
            await self.feed(text, market_enabled=False)
        await self.choose("RUB")
        await self.choose("save")
        self.assertEqual(await self.store.positions(1), [("bond", "OFZ", 3)])
        await self.feed(callback="new_event", market_enabled=False)
        await self.choose("coupon")
        await self.feed("OFZ", market_enabled=False)
        await self.feed((today() + timedelta(days=2)).isoformat(), market_enabled=False)
        await self.feed("30", market_enabled=False)
        await self.choose("RUB")
        await self.choose("save")
        await self.assert_text("Выберите", callback="manage_event_list_0", market_enabled=False)
        await self.feed(callback="manage_event_edit_1", market_enabled=False)
        await self.choose("today")
        await self.feed("29", market_enabled=False)
        await self.choose("save")
        self.assertEqual((await self.store.journal(1))[2][0][4], "29")
        self.assertEqual(await CalendarStore(self.path).events(1), [])

        await self.feed(callback="new_calculator", market_enabled=False)
        for text in ("1000", "100", "0", "100", "1", "01.01.2026", "01.01.2027", "0", "RUB", "2027-01-01"):
            await self.feed(text, market_enabled=False)
        result = await self.choose("save")
        self.assertIn("10.00%", result[-1].text)
