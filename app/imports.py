import asyncio
import csv
import io
import json
import secrets
import time
from decimal import Decimal

from app.moex import TICKER_PATTERN
from app.portfolio import JournalError, PortfolioStore
from app.portfolio_handlers import parse_payment, parse_trade

MAX_BYTES = 1_000_000
MAX_ROWS = 1000
PREVIEW_TTL = 1800
COLUMNS = ["source", "operation_id", "type", "kind", "ticker", "date",
           "quantity", "price", "currency", "fee", "amount"]


def parse_csv(content: bytes) -> list[dict]:
    if len(content) > MAX_BYTES:
        raise ValueError("Размер CSV превышает 1 МБ.")
    try:
        text = content.decode("utf-8-sig")
        delimiter = ";" if ";" in text.splitlines()[0] else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter, strict=True)
        if reader.fieldnames != COLUMNS:
            raise ValueError("Заголовок файла не соответствует формату FinScope v1.")
        operations = []
        identities = {}
        for line, row in enumerate(reader, 2):
            if len(operations) >= MAX_ROWS:
                raise ValueError("В файле больше 1000 строк.")
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError
                row = {key: value.strip() for key, value in row.items()}
                source, identifier = row["source"], row["operation_id"]
                if not 1 <= len(source) <= 80 or not 1 <= len(identifier) <= 100:
                    raise ValueError
                side, kind, ticker = row["type"].lower(), row["kind"].lower(), row["ticker"].upper()
                if kind not in {"stock", "bond"} or not TICKER_PATTERN.fullmatch(ticker):
                    raise ValueError
                if side in {"buy", "sell"}:
                    if row["amount"]:
                        raise ValueError
                    details = list(parse_trade([row["date"], side, row["quantity"], row["price"],
                                                row["currency"], row["fee"]]))
                    # Canonical decimal strings ensure 100 and 100.00 compare equally.
                    details[3] = format(Decimal(details[3]).normalize(), "f")
                    details[5] = format(Decimal(details[5]).normalize(), "f")
                else:
                    if (side not in {"dividend", "coupon"} or row["quantity"] or row["price"] or row["fee"]
                            or (side == "dividend" and kind != "stock")
                            or (side == "coupon" and kind != "bond")):
                        raise ValueError
                    details = list(parse_payment([side, ticker, row["date"], row["amount"], row["currency"]]))
                    details[3] = format(Decimal(details[3]).normalize(), "f")
                operation = dict(source=source, operation_id=identifier, type=side, kind=kind,
                                 ticker=ticker, details=details)
            except (ValueError, TypeError):
                raise ValueError(f"Строка {line}: проверьте тип операции, дату, числа и валюту.") from None
            identity = source, identifier
            if identity in identities and identities[identity] != operation:
                raise ValueError(f"Строка {line}: один ID относится к разным операциям.")
            identities[identity] = operation
            operations.append(operation)
        if not operations:
            raise ValueError("В файле нет операций.")
        return operations
    except (UnicodeError, csv.Error, IndexError):
        raise ValueError("Нужен корректный CSV в кодировке UTF-8.") from None


def packed(operation: dict) -> str:
    return json.dumps(operation, ensure_ascii=False, sort_keys=True)


def check_overlap(db, user_id: int, operation: dict) -> None:
    kind, ticker, details = operation["kind"], operation["ticker"], operation["details"]
    if operation["type"] in {"buy", "sell"}:
        day, side, quantity, price, currency, fee = details
        candidates = db.execute("""
            SELECT price,fee FROM trades
            WHERE user_id=? AND kind=? AND ticker=? AND trade_date=?
                AND side=? AND quantity=? AND currency=?
        """, (user_id, kind, ticker, day, side, quantity, currency))
        overlap = any(Decimal(p) == Decimal(price) and Decimal(f) == Decimal(fee)
                      for p, f in candidates)
    else:
        payment_kind, ticker, day, amount, currency = details
        candidates = db.execute("""
            SELECT amount FROM portfolio_payments
            WHERE user_id=? AND kind=? AND ticker=? AND paid_on=? AND currency=?
        """, (user_id, payment_kind, ticker, day, currency))
        overlap = any(Decimal(row[0]) == Decimal(amount) for row in candidates)
    if overlap:
        raise JournalError(
            f"{ticker}: найдена похожая операция с другим ID или из ручного журнала. "
            "Проверьте её и исключите пересечение из файла."
        )


def apply_operations(db, store: PortfolioStore, user_id: int, operations: list[dict]) -> tuple[int, int]:
    added = skipped = 0
    keys = set()
    # Chronological order, retaining file order within the same date.
    ordered = sorted(operations, key=lambda op: op["details"][0] if op["type"] in {"buy", "sell"}
                     else op["details"][2])
    for operation in ordered:
        payload = packed(operation)
        identity = user_id, operation["source"], operation["operation_id"]
        existing = db.execute("""
            SELECT payload FROM imported_operations
            WHERE user_id = ? AND source = ? AND operation_id = ?
        """, identity).fetchone()
        if existing:
            if existing[0] != payload:
                raise JournalError("ID ранее импортированной операции содержит другие данные.")
            skipped += 1
            continue
        kind, ticker, details = operation["kind"], operation["ticker"], operation["details"]
        check_overlap(db, user_id, operation)
        if operation["type"] in {"buy", "sell"}:
            key = user_id, kind, ticker
            if store._opening(db, key) is None:
                if db.execute("SELECT 1 FROM positions WHERE user_id = ? AND kind = ? AND ticker = ?", key).fetchone():
                    raise JournalError(f"{ticker}: сначала задайте начальный остаток через /trade_open.")
                db.execute("INSERT INTO trade_openings VALUES (?, ?, ?, 0, NULL, NULL)", key)
            db.execute("""
                INSERT INTO trades (user_id,kind,ticker,trade_date,side,quantity,price,currency,fee)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (*key, *details))
            keys.add(key)
        else:
            db.execute("""
                INSERT INTO portfolio_payments (user_id,kind,ticker,paid_on,amount,currency)
                VALUES (?,?,?,?,?,?)
            """, (user_id, *details))
        db.execute("""
            INSERT INTO imported_operations (user_id,source,operation_id,payload) VALUES (?,?,?,?)
        """, (*identity, payload))
        added += 1
    for key in keys:
        store._sync_position(db, key)
    return added, skipped


async def prepare_import(store: PortfolioStore, user_id: int, content: bytes, *, filename: str = "report.csv"):
    if filename.lower().endswith(".xlsx"):
        from app.xlsx_import import xlsx_to_csv
        content = await asyncio.to_thread(xlsx_to_csv, content)
    operations = await asyncio.to_thread(parse_csv, content)
    return await asyncio.to_thread(_prepare, store, user_id, operations)


def _prepare(store, user_id, operations):
    token = secrets.token_hex(12)
    with store._transaction() as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("SAVEPOINT preview")
        added, skipped = apply_operations(db, store, user_id, operations)
        db.execute("ROLLBACK TO preview")
        db.execute("RELEASE preview")
        db.execute("DELETE FROM import_previews WHERE created_at < ? OR user_id = ?",
                   (int(time.time()) - PREVIEW_TTL, user_id))
        db.execute("INSERT INTO import_previews VALUES (?,?,?,?)",
                   (token, user_id, json.dumps(operations, ensure_ascii=False), int(time.time())))
    return token, operations, added, skipped


async def finish_import(store: PortfolioStore, user_id: int, token: str, confirm: bool):
    return await asyncio.to_thread(_finish, store, user_id, token, confirm)


def _finish(store, user_id, token, confirm):
    with store._transaction() as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload,created_at FROM import_previews WHERE token = ? AND user_id = ?",
                         (token, user_id)).fetchone()
        if row is None or row[1] < time.time() - PREVIEW_TTL:
            raise JournalError("Предпросмотр истёк или уже обработан. Загрузите файл снова.")
        result = apply_operations(db, store, user_id, json.loads(row[0])) if confirm else (0, 0)
        db.execute("DELETE FROM import_previews WHERE token = ? AND user_id = ?", (token, user_id))
        return result
