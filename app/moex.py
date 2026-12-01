import re
from decimal import Decimal, InvalidOperation

import httpx

ISS_URL = "https://iss.moex.com/iss"
MARKETS_URL = "engines/stock/markets"
CURRENCIES = {"SUR": "RUB", "RUR": "RUB"}
TICKER_PATTERN = re.compile(r"[A-Z0-9_-]{1,20}")


def rows(payload: dict, table: str) -> list[dict]:
    block = payload.get(table, {})
    if not isinstance(block, dict):
        raise ValueError(f"Некорректная таблица MOEX: {table}")
    columns, data = block.get("columns", []), block.get("data", [])
    if (not isinstance(columns, list) or not all(isinstance(key, str) for key in columns)
            or not isinstance(data, list)
            or any(not isinstance(row, list) or len(row) != len(columns)
                   or any(isinstance(value, (list, dict)) for value in row) for row in data)):
        raise ValueError(f"Некорректные строки MOEX: {table}")
    return [dict(zip(columns, row)) for row in data]


def number(value):
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


async def request(client, path, **params):
    response = await client.get(
        f"{ISS_URL}/{path}.json", params={"iss.meta": "off", **params}
    )
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    payload = response.json(parse_float=Decimal, parse_constant=lambda _: None)
    if not isinstance(payload, dict):
        raise ValueError("Некорректный ответ MOEX")
    return payload


async def search_stocks(client: httpx.AsyncClient, query: str):
    payload = await request(client, "securities", q=query, **{
        "iss.only": "securities",
        "securities.columns": "secid,shortname,name,is_traded,primary_boardid",
    })
    matches = {}
    for row in rows(payload, "securities"):
        if row.get("is_traded") == 1 and row.get("primary_boardid") == "TQBR":
            ticker = row.get("secid")
            if isinstance(ticker, str) and TICKER_PATTERN.fullmatch(ticker):
                matches[ticker] = row.get("shortname") or row.get("name") or ticker
    return sorted(matches.items(), key=lambda item: (
        item[0] != query.upper(), not item[0].startswith(query.upper())
    ))[:10]


async def get_quote(client, market, board, ticker):
    payload = await request(
        client, f"{MARKETS_URL}/{market}/boards/{board}/securities/{ticker}",
        **{"iss.only": "securities,marketdata"},
    )
    securities = rows(payload, "securities")
    if not securities:
        return None

    security = securities[0]
    market_data = next(iter(rows(payload, "marketdata")), {})
    last = number(market_data.get("LAST"))
    previous = number(security.get("PREVPRICE"))
    last = last if last is not None and last > 0 else None
    previous = previous if previous is not None and previous > 0 else None
    if last is not None:
        price_label = "Последняя доступная сделка"
    elif previous is not None:
        price_label = "Предыдущее закрытие"
    else:
        price_label = "Цена недоступна"

    change = None
    if last is not None and previous is not None and previous > 0:
        change = (last - previous) / previous * 100

    return {
        "ticker": security.get("SECID") or ticker,
        "name": security.get("SHORTNAME") or ticker,
        "price": last if last is not None else previous,
        "price_label": price_label,
        "last": last,
        "change": change,
        "update_time": market_data.get("UPDATETIME"),
        "security": security,
        "market_data": market_data,
    }


async def get_stock(ticker: str, client: httpx.AsyncClient | None = None):
    if client is None:
        async with httpx.AsyncClient(timeout=15) as session:
            return await get_stock(ticker, session)
    stock = await get_quote(client, "shares", "TQBR", ticker.upper())
    if stock is not None:
        currency = stock["security"].get("CURRENCYID")
        stock["unit"] = CURRENCIES.get(currency, currency)
    return stock
