from collections import defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal

from app.bonds import full_unit_price


@dataclass
class Lot:
    quantity: int
    cost: Decimal | None
    currency: str | None


@dataclass
class InstrumentResult:
    lots: deque[Lot] = field(default_factory=deque)
    realized: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    skipped_sales: int = 0
    sales: list[tuple[str, str, Decimal | None]] = field(default_factory=list)

    def sell(self, quantity, proceeds, currency):
        cost = Decimal(0)
        comparable = True
        while quantity:
            lot = self.lots[0]
            consumed = min(quantity, lot.quantity)
            if lot.cost is not None:
                portion = lot.cost if consumed == lot.quantity else lot.cost * consumed / lot.quantity
                lot.cost -= portion
                cost += portion
            if lot.cost is None or lot.currency != currency:
                comparable = False
            lot.quantity -= consumed
            quantity -= consumed
            if not lot.quantity:
                self.lots.popleft()
        if comparable:
            profit = proceeds - cost
            self.realized[currency] += profit
            return profit
        self.skipped_sales += 1
        return None


def journal_results(openings, trades):
    results = defaultdict(InstrumentResult)
    for kind, ticker, quantity, unit_cost, currency in openings:
        cost = Decimal(unit_cost) * quantity if unit_cost is not None else None
        results[kind, ticker].lots.append(Lot(quantity, cost, currency))
    for _, day, side, ticker, quantity, price, currency, fee, kind in reversed(trades):
        result = results[kind, ticker]
        gross = Decimal(price) * quantity
        if side == "buy":
            result.lots.append(Lot(quantity, gross + Decimal(fee), currency))
        else:
            profit = result.sell(quantity, gross - Decimal(fee), currency)
            result.sales.append((day, currency, profit))
    return results


def open_profit(kind, lots, quote):
    if quote is None or quote["price"] is None:
        return None, "котировка недоступна"
    price = quote["price"]
    if kind == "stock":
        currency = quote["unit"]
    else:
        currency = quote["face_unit"]
        price = full_unit_price(quote)
        if price is None:
            return None, "нет сопоставимых данных о номинале и НКД"
    if any(lot.cost is None or lot.currency != currency for lot in lots):
        return None, "себестоимость неизвестна или указана в другой валюте"
    return (sum(price * lot.quantity - lot.cost for lot in lots), currency), None


def average_cost(lots: deque[Lot]) -> tuple[Decimal, str] | None:
    if not lots:
        return None
    currency = lots[0].currency
    if currency is None or any(lot.cost is None or lot.currency != currency for lot in lots):
        return None
    return sum(lot.cost for lot in lots) / sum(lot.quantity for lot in lots), currency
