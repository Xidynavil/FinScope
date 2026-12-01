import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from aiohttp import web

from app.personal import PersonalStore
from app.portfolio import PortfolioStore
from app.web import AUTH_TTL, create_app, verify_init_data
from app.keyboards import main_keyboard
from app.miniapp_config import miniapp_url

TOKEN = "123:only-a-test-token"


def signed(user=1, timestamp=None, **extra):
    fields = dict(auth_date=str(int(time.time()) if timestamp is None else timestamp),
                  user=json.dumps({"id": user, "first_name": "Tester"}, separators=(",", ":")), **extra)
    message = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class MiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = PortfolioStore(Path(directory.name) / "test.sqlite3")
        await self.store.initialize()
        self.client = TestClient(TestServer(create_app(self.store, TOKEN, frozenset({1, 2}))))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    def headers(self, user=1):
        return {"X-Telegram-Init-Data": signed(user)}

    def body(self, **changes):
        body = dict(kind="stock", ticker="SBER", date="2026-11-01", side="buy", quantity="10",
                    price="100.12345678", currency="RUB", fee="5", request_id="abcde-12345678900")
        body.update(changes)
        return body

    async def test_authentication_and_private_data(self):
        await self.store.set_position(1, "stock", "PRIVATE", 3)
        for header in ({}, {"X-Telegram-Init-Data": signed(1).replace("Tester", "Attacker")},
                       {"X-Telegram-Init-Data": signed(1, int(time.time()) - AUTH_TTL - 1)},
                       {"X-Telegram-Init-Data": signed(1, int(time.time()) + 90)}):
            response = await self.client.get("/api/portfolio", headers=header)
            self.assertEqual(response.status, 401)
        self.assertEqual((await self.client.get("/api/portfolio", headers=self.headers(3))).status, 403)
        response = await self.client.get("/api/portfolio", headers=self.headers(2))
        self.assertEqual((await response.json())["positions"], [])
        response = await self.client.get("/api/portfolio", headers=self.headers())
        self.assertEqual((await response.json())["positions"][0]["ticker"], "PRIVATE")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        with self.assertRaises(web.HTTPUnauthorized):
            verify_init_data(signed() + "&auth_date=1", TOKEN)

    async def test_trade_financials_idempotency_and_privacy_deletion(self):
        results = await asyncio.gather(*(
            self.client.post("/api/trades", json=self.body(), headers=self.headers()) for _ in range(2)
        ))
        self.assertEqual(sorted(response.status for response in results), [200, 201])
        self.assertEqual(len((await self.store.journal(1))[1]), 1)
        conflict = await self.client.post("/api/trades", json=self.body(quantity="20"), headers=self.headers())
        self.assertEqual(conflict.status, 409)
        response = await self.client.get("/api/portfolio", headers=self.headers())
        data = await response.json()
        self.assertEqual(data["currencies"]["RUB"]["cost"], "1006.23456780")
        self.assertEqual(data["positions"][0]["average"], "100.62345678")
        sale = self.body(side="sell", quantity="4", price="120", fee="2", request_id="abcde-22222222222")
        self.assertEqual((await self.client.post("/api/trades", json=sale, headers=self.headers())).status, 201)
        data = await (await self.client.get("/api/portfolio", headers=self.headers())).json()
        self.assertEqual(data["currencies"]["RUB"]["realized"], "75.50617288")
        self.assertEqual(data["positions"][0]["quantity"], 6)
        personal = PersonalStore(self.store.path)
        exported = json.loads(await personal.export(1))
        self.assertEqual(len(exported["data"]["miniapp_requests"]), 2)
        await personal.delete(1, await personal.deletion_token(1))
        self.assertEqual(await self.store._query("SELECT * FROM miniapp_requests"), [])

    async def test_validation_no_partial_write(self):
        cases = [
            self.body(quantity="-1"), self.body(price="NaN"), self.body(price="0"), self.body(fee="-1"),
            self.body(date="2099-11-01"), self.body(date="2026-02-30"), self.body(user_id="2"),
            self.body(ticker="../secret"), self.body(quantity=10),
        ]
        for body in cases:
            with self.subTest(body=body):
                response = await self.client.post("/api/trades", json=body, headers=self.headers())
                self.assertEqual(response.status, 400)
        self.assertEqual((await self.client.post("/api/trades", json=self.body(side="sell"),
                                                headers=self.headers())).status, 409)
        self.assertEqual(await self.store.positions(1), [])
        self.assertEqual(await self.store._query("SELECT * FROM miniapp_requests"), [])
        self.assertEqual((await self.client.post("/api/trades", json=self.body(), headers={})).status, 401)

    async def test_assets_demo_and_rate_limit(self):
        for path in ("/", "/assets/app.js", "/assets/style.css"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertIn("Content-Security-Policy", response.headers)
        self.assertEqual((await self.client.get("/assets/secret.py")).status, 404)
        for _ in range(30):
            self.assertEqual((await self.client.get("/api/portfolio", headers=self.headers())).status, 200)
        self.assertEqual((await self.client.get("/api/portfolio", headers=self.headers())).status, 429)
        demo = TestClient(TestServer(create_app(self.store, "", demo=True)))
        self.addAsyncCleanup(demo.close)
        await demo.start_server()
        self.assertTrue((await (await demo.get("/api/portfolio")).json())["demo"])
        self.assertEqual((await demo.post("/api/trades", json=self.body())).status, 403)

    async def test_bot_button_and_url(self):
        with patch.dict("os.environ", FINSCOPE_MINIAPP_URL="https://finscope.example"):
            button = main_keyboard().inline_keyboard[0][0]
            self.assertEqual(button.web_app.url, "https://finscope.example")
            self.assertIsNone(main_keyboard(include_miniapp=False).inline_keyboard[0][0].web_app)
        for value in ("http://example.com", "https://user:password@example.com", "https://example.com/?token=x"):
            with patch.dict("os.environ", FINSCOPE_MINIAPP_URL=value), self.assertRaises(ValueError):
                miniapp_url()
