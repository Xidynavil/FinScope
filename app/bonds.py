from datetime import date
from decimal import Decimal

import httpx

from app.moex import CURRENCIES, TICKER_PATTERN, get_quote, number, request, rows


def clean_unit_price(quote: dict) -> Decimal | None:
    price, nominal = quote["price"], quote["face_value"]
    if price is None or nominal is None or nominal <= 0 or not quote["face_unit"]:
        return None
    return price * nominal / 100


def full_unit_price(quote: dict) -> Decimal | None:
    clean, accrued = clean_unit_price(quote), quote["accrued_interest"]
    if clean is None or accrued is None or quote["face_unit"] != quote["settlement_unit"]:
        return None
    return clean + accrued


async def get_bond(code: str, client: httpx.AsyncClient):
    code = code.upper()
    payload = await request(client, "securities", q=code, **{
        "iss.only": "securities",
        "securities.columns": "secid,isin,is_traded,primary_boardid",
    })
    for security in rows(payload, "securities"):
        board = security.get("primary_boardid")
        ticker = security.get("secid")
        if (security.get("is_traded") != 1
                or not isinstance(board, str) or not TICKER_PATTERN.fullmatch(board)
                or not isinstance(ticker, str) or not TICKER_PATTERN.fullmatch(ticker)):
            continue
        if code not in (ticker, security.get("isin")):
            continue

        bond = await get_quote(client, "bonds", board, ticker)
        if bond is None:
            continue
        details = bond["security"]
        face_unit = details.get("FACEUNIT")
        settlement_unit = details.get("CURRENCYID")
        bond.update(
            isin=details.get("ISIN") or security.get("isin"),
            face_value=number(details.get("FACEVALUE")),
            face_unit=CURRENCIES.get(face_unit, face_unit),
            accrued_interest=number(details.get("ACCRUEDINT")),
            settlement_unit=CURRENCIES.get(settlement_unit, settlement_unit),
            coupon=number(details.get("COUPONVALUE")),
            next_coupon=parse_date(details.get("NEXTCOUPON")),
            maturity=parse_date(details.get("MATDATE")),
            trade_yield=(
                number(bond["market_data"].get("YIELD")) if bond["last"] is not None else None
            ),
        )
        return bond
    return None


def parse_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
