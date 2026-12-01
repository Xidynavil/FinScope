import unittest

import test_mvp
from app.main import dp
from app.dialogs import Form
from app.personal import PersonalStore


class DialogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_mvp.MVPTests.asyncSetUp
    feed = test_mvp.MVPTests.feed
    assert_text = test_mvp.MVPTests.assert_text

    async def asyncTearDown(self):
        for user in (1, 2):
            await dp.fsm.get_context(bot=self.bot, chat_id=user, user_id=user).clear()

    async def choose(self, action, user=1):
        state = dp.fsm.get_context(bot=self.bot, chat_id=user, user_id=user)
        data = await state.get_data()
        return await self.feed(callback=f"form_{data['token']}_{action}", user=user, market_enabled=False)

    async def test_trade_validation_back_confirm_and_stale_buttons(self):
        await self.feed(callback="new_trade", market_enabled=False)
        state = dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)
        old = (await state.get_data())["token"]
        await self.choose("stock")
        await self.choose("buy")
        await self.feed("sber", market_enabled=False)
        await self.feed("31.02.2026", market_enabled=False)
        self.assertEqual((await state.get_data())["index"], 3)
        await self.choose("today")
        await self.feed("-2", market_enabled=False)
        self.assertEqual((await state.get_data())["index"], 4)
        await self.feed("10", market_enabled=False)
        await self.feed("100,50", market_enabled=False)
        await self.choose("RUB")
        await self.choose("0")
        data = await state.get_data()
        self.assertEqual(data["index"], 8)
        self.assertEqual(await self.store.positions(1), [])
        # Go back and replace the fee, then save.
        await self.choose("back")
        await self.feed("5", market_enabled=False)
        token = (await state.get_data())["token"]
        result = await self.choose("save")
        self.assertIn("Остаток SBER: 10 шт.", result[-1].text)
        self.assertIsNone(await state.get_state())
        replay = await self.feed(callback=f"form_{token}_save", market_enabled=False)
        self.assertTrue(replay[-1].show_alert)
        await self.feed(callback=f"form_{old}_stock", market_enabled=False)
        _, trades, _ = await self.store.journal(1)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0][5], "100.50")
        self.assertEqual(trades[0][7], "5")

    async def test_payment_goal_cancel_privacy_and_navigation(self):
        await self.feed(callback="new_payment", market_enabled=False)
        await self.choose("coupon")
        await self.feed("OFZ", market_enabled=False)
        await self.choose("today")
        await self.feed("35,40", market_enabled=False)
        await self.choose("RUB")
        token = (await dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1).get_data())["token"]
        foreign = await self.feed(callback=f"form_{token}_save", user=2, market_enabled=False)
        self.assertTrue(foreign[-1].show_alert)
        await self.choose("save")
        payments = (await self.store.journal(1))[2]
        self.assertEqual(payments[0][4], "35.40")
        self.assertEqual((await self.store.journal(2))[2], [])
        await self.feed(callback="new_goal", market_enabled=False)
        await self.choose("capital")
        await self.feed("Моя цель", market_enabled=False)
        await self.feed("1000000", market_enabled=False)
        await self.feed("0", market_enabled=False)
        await self.choose("RUB")
        await self.feed("01.01.2099", market_enabled=False)
        await self.choose("save")
        self.assertEqual(len(await PersonalStore(self.path).goals(1)), 1)
        await self.feed(callback="new_trade", market_enabled=False)
        await self.choose("cancel")
        self.assertEqual(await self.store.positions(1), [])
        await self.feed(callback="new_trade", market_enabled=False)
        await self.feed(callback="menu_portfolio", market_enabled=False)
        state = dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)
        self.assertIsNone(await state.get_state())
        await self.feed(callback="new_goal", market_enabled=False)
        await self.feed("/cancel", market_enabled=False)
        self.assertIsNone(await state.get_state())

    async def test_sale_failure_keeps_draft_and_no_write(self):
        await self.feed(callback="new_trade", market_enabled=False)
        await self.choose("stock")
        await self.choose("sell")
        await self.feed("SBER", market_enabled=False)
        await self.choose("today")
        await self.feed("3", market_enabled=False)
        await self.feed("100", market_enabled=False)
        await self.choose("RUB")
        await self.choose("0")
        failure = await self.choose("save")
        self.assertIn("недостаточно бумаг", failure[-1].text)
        self.assertEqual(await self.store.positions(1), [])
        self.assertEqual((await self.store.journal(1))[1], [])
        state = dp.fsm.get_context(bot=self.bot, chat_id=1, user_id=1)
        self.assertEqual(await state.get_state(), Form.input.state)
        await self.choose("cancel")
