"""Telegram Mini App and API, served from the same origin."""
import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from aiohttp import web
from dotenv import load_dotenv

from app.access import allowed_users
from app.insights import summarize
from app.portfolio import JournalError, PortfolioStore
from app.portfolio_handlers import parse_trade
from app.moex import TICKER_PATTERN
from app.profit import average_cost, journal_results

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("miniapp")
AUTH_TTL = 3600


def verify_init_data(raw: str, token: str, *, now: int | None = None) -> int:
    try:
        if not raw or len(raw) > 12000:
            raise ValueError
        pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=30)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        received = fields.pop("hash")
        if not re.fullmatch(r"[0-9a-f]{64}", received):
            raise ValueError
        check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            raise ValueError
        age = (int(time.time()) if now is None else now) - int(fields["auth_date"])
        if not -30 <= age <= AUTH_TTL:
            raise ValueError
        user = json.loads(fields["user"])
        identifier = user["id"]
        if type(identifier) is not int or not 0 < identifier < 2**52:
            raise ValueError
        return identifier
    except (ValueError, KeyError, TypeError):
        raise web.HTTPUnauthorized(text="Откройте приложение заново через Telegram.") from None


@dataclass
class Settings:
    store: PortfolioStore
    token: str
    users: frozenset[int] | None
    demo: bool


SETTINGS = web.AppKey("settings", Settings)
LIMITS = web.AppKey("limits", OrderedDict)
USER_ID = web.RequestKey("user_id", int)


@web.middleware
async def guard(request: web.Request, handler):
    try:
        if request.path.startswith("/api/"):
            settings = request.app[SETTINGS]
            if settings.demo:
                request[USER_ID] = 1
                if request.method != "GET":
                    raise web.HTTPForbidden(text="В демоверсии запись отключена.")
            else:
                user_id = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""), settings.token)
                if settings.users is not None and user_id not in settings.users:
                    raise web.HTTPForbidden(text="Доступ открыт участникам закрытого тестирования.")
                request[USER_ID] = user_id
            now = time.monotonic()
            limits = request.app[LIMITS]
            while limits and now - next(iter(limits.values()))[0] >= 10:
                limits.popitem(last=False)
            key = request[USER_ID]
            started, count = limits.get(key, (now, 0))
            if count >= 30:
                raise web.HTTPTooManyRequests(text="Подождите несколько секунд и повторите запрос.")
            limits[key] = started, count + 1
        response = await handler(request)
    except web.HTTPException as error:
        response = web.json_response({"error": error.text}, status=error.status)
    except JournalError as error:
        response = web.json_response({"error": str(error)}, status=409)
    except sqlite3.Error:
        logging.error("Ошибка SQLite в Mini App")
        response = web.json_response({"error": "Данные временно недоступны. Попробуйте позже."}, status=503)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'"
    )
    return response


async def portfolio(request: web.Request):
    settings = request.app[SETTINGS]
    snapshot = await settings.store.dashboard_data(request[USER_ID])
    summary = summarize(snapshot)
    results = journal_results(snapshot[0], snapshot[1])
    currencies = {}
    for code, data in sorted(summary.currencies.items()):
        currencies[code] = {key: format(getattr(data, key), "f") for key in (
            "cost", "realized", "dividends", "coupons", "fees", "estimate", "unrealized", "closed_total")}
        currencies[code].update(valued=data.valued, comparable=data.comparable)
        currencies[code]["payments"] = format(data.dividends + data.coupons, "f")
    positions = []
    for kind, ticker, quantity in snapshot[3]:
        result = results.get((kind, ticker))
        average = average_cost(result.lots) if result else None
        cost = {}
        for lot in result.lots if result else ():
            if lot.cost is not None and lot.currency:
                cost[lot.currency] = cost.get(lot.currency, 0) + lot.cost
        positions.append(dict(kind=kind, ticker=ticker, quantity=quantity,
                              costs={code: format(value, "f") for code, value in cost.items()},
                              average=format(average[0], "f") if average else None,
                              currency=average[1] if average else None))
    return web.json_response(dict(
        demo=settings.demo, positions=positions, currencies=currencies,
        unknown_cost=summary.unknown_cost, skipped_sales=summary.skipped_sales,
        recent=[dict(date=day, description=text) for day, text in summary.recent],
        source="Личный журнал", estimate_dates=summary.estimate_dates,
        price_updated_at=summary.price_updated_at,
    ))


def parse_body(body: object) -> tuple[str, str, tuple, str]:
    if not isinstance(body, dict) or set(body) != {
        "kind", "ticker", "date", "side", "quantity", "price", "currency", "fee", "request_id"
    } or any(not isinstance(value, str) for value in body.values()):
        raise ValueError("Проверьте поля сделки.")
    kind, ticker = body["kind"], body["ticker"].strip().upper()
    if kind not in {"stock", "bond"} or not TICKER_PATTERN.fullmatch(ticker):
        raise ValueError("Проверьте тип и код бумаги.")
    details = parse_trade([body[key].strip() for key in (
        "date", "side", "quantity", "price", "currency", "fee")])
    if details[0] > datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat():
        raise ValueError("Дата сделки должна быть сегодняшней или прошедшей.")
    request_id = body["request_id"]
    if not re.fullmatch(r"[a-f0-9-]{16,64}", request_id):
        raise ValueError("Повторите отправку формы.")
    return kind, ticker, details, request_id


def write_trade(store: PortfolioStore, user_id: int, kind: str, ticker: str,
                details: tuple, request_id: str):
    payload = json.dumps((kind, ticker, details), ensure_ascii=False)
    with store._transaction() as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT payload,trade_id FROM miniapp_requests WHERE user_id=? AND request_id=?",
            (user_id, request_id)).fetchone()
        if existing:
            if existing[0] != payload:
                raise JournalError("Этот запрос уже использован для другой сделки.")
            return existing[1], True
        trade_id, _ = store._apply_trade(db, (user_id, kind, ticker), "add", details)
        db.execute("INSERT INTO miniapp_requests VALUES (?,?,?,?)", (user_id, request_id, payload, trade_id))
        return trade_id, False


async def trade(request: web.Request):
    import asyncio
    try:
        if request.content_type != "application/json":
            raise ValueError("Нужен JSON.")
        body = await request.json()
        kind, ticker, details, request_id = parse_body(body)
    except (ValueError, TypeError) as error:
        return web.json_response({"error": str(error) or "Проверьте дату, количество и суммы."}, status=400)
    trade_id, duplicate = await asyncio.to_thread(
        write_trade, request.app[SETTINGS].store, request[USER_ID], kind, ticker, details, request_id)
    return web.json_response({"trade_id": trade_id, "duplicate": duplicate}, status=200 if duplicate else 201)


async def static_file(request: web.Request):
    filename = request.match_info.get("filename", "index.html")
    if filename not in {"index.html", "app.js", "style.css"}:
        raise web.HTTPNotFound()
    content_type = {"index.html": "text/html", "app.js": "application/javascript", "style.css": "text/css"}
    return web.Response(body=(ASSETS / filename).read_bytes(), content_type=content_type[filename])


def create_app(store: PortfolioStore, token: str, users: frozenset[int] | None = None,
               *, demo: bool = False) -> web.Application:
    if not demo and not token:
        raise ValueError("Для API требуется BOT_TOKEN.")
    app = web.Application(middlewares=[guard], client_max_size=16384)
    app[SETTINGS] = Settings(store, token, users, demo)
    app[LIMITS] = OrderedDict()
    app.router.add_get("/", static_file)
    app.router.add_get("/assets/{filename}", static_file)
    app.router.add_get("/api/portfolio", portfolio)
    app.router.add_post("/api/trades", trade)
    return app


async def application(demo: bool):
    import tempfile
    if demo:
        directory = tempfile.TemporaryDirectory(prefix="finscope-demo-")
        store = PortfolioStore(Path(directory.name) / "demo.sqlite3")
        await store.initialize()
        for ticker, quantity, price in (("SBER", 40, "310"), ("LKOH", 5, "6900")):
            await store.add_trade(1, "stock", ticker, ("2026-10-01", "buy", quantity, price, "RUB", "15"))
        await store.add_trade(1, "stock", "SBER", ("2026-11-01", "sell", 10, "335", "RUB", "5"))
        await store.add_payment(1, ("dividend", "LKOH", "2026-11-02", "2400", "RUB"))
        app = create_app(store, "", demo=True)
        async def cleanup(_):
            directory.cleanup()
        app.on_cleanup.append(cleanup)
        return app
    load_dotenv(ROOT / ".env")
    store = PortfolioStore(Path(os.getenv("FINSCOPE_DB_PATH") or ROOT / "finscope.sqlite3"))
    await store.initialize()
    return create_app(store, os.getenv("BOT_TOKEN", ""), allowed_users(os.getenv("FINSCOPE_ALLOWED_USERS")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", help="Read-only preview with temporary synthetic data")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    args = parser.parse_args()
    if args.demo and args.host != "127.0.0.1":
        parser.error("Демонстрация доступна только на 127.0.0.1.")
    web.run_app(application(args.demo), host=args.host, port=args.port, access_log=None)
