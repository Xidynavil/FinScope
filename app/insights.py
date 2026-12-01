from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from app.profit import journal_results

ZERO = Decimal(0)
LABELS = {"buy": "Покупка", "sell": "Продажа", "dividend": "Дивиденды", "coupon": "Купон"}
ASSETS = {"stock": "Акции", "bond": "Облигации"}


@dataclass
class CurrencySummary:
    cost: Decimal = ZERO
    realized: Decimal = ZERO
    dividends: Decimal = ZERO
    coupons: Decimal = ZERO
    fees: Decimal = ZERO
    estimate: Decimal = ZERO
    unrealized: Decimal = ZERO
    valued: int = 0
    comparable: int = 0
    allocation: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    holdings: dict[tuple[str, str], Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    monthly: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    yearly: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    monthly_fees: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    payments: dict[str, list[Decimal]] = field(default_factory=lambda: defaultdict(lambda: [ZERO, ZERO]))
    instruments: dict[tuple[str, str], Decimal] = field(default_factory=lambda: defaultdict(Decimal))

    @property
    def closed_total(self) -> Decimal:
        return self.realized + self.dividends + self.coupons


@dataclass
class PortfolioSummary:
    positions: int
    currencies: dict[str, CurrencySummary]
    recent: list[tuple[str, str]]
    unknown_cost: int
    skipped_sales: int
    estimate_dates: list[str]
    price_updated_at: str | None
    open_keys: set[tuple[str, str]]


def money(value: Decimal, *, signed: bool = False) -> str:
    formatted = f"{value:+,.2f}" if signed else f"{value:,.2f}"
    return formatted.replace(",", " ").replace(".", ",")


def summarize(snapshot: tuple) -> PortfolioSummary:
    openings, trades, payments, positions, prices = snapshot
    currencies = defaultdict(CurrencySummary)
    results = journal_results(openings, trades)
    unknown_cost = skipped_sales = 0
    for key, result in results.items():
        skipped_sales += result.skipped_sales
        for day, currency, amount in result.sales:
            if amount is None:
                continue
            data = currencies[currency]
            data.realized += amount
            data.monthly[day[:7]] += amount
            data.yearly[day[:4]] += amount
            data.instruments[key] += amount

    manual = {(kind, ticker): (Decimal(price), currency, day, updated)
              for kind, ticker, price, currency, day, updated in prices}
    estimate_dates = []
    updates = []
    for kind, ticker, quantity in positions:
        key = kind, ticker
        result = results.get(key)
        lots = result.lots if result else ()
        if not lots or any(lot.cost is None or lot.currency is None for lot in lots):
            unknown_cost += 1
        for lot in lots:
            if lot.cost is not None and lot.currency is not None:
                data = currencies[lot.currency]
                data.cost += lot.cost
                data.allocation[kind] += lot.cost
                data.holdings[key] += lot.cost
        if key in manual:
            price, currency, day, updated = manual[key]
            data = currencies[currency]
            estimate = quantity * price
            data.estimate += estimate
            data.valued += 1
            estimate_dates.append(day)
            updates.append(updated)
            if lots and all(lot.cost is not None and lot.currency == currency for lot in lots):
                data.unrealized += estimate - sum(lot.cost for lot in lots)
                data.comparable += 1

    recent = []
    for _, day, side, ticker, quantity, price, currency, fee, _ in trades:
        data = currencies[currency]
        data.fees += Decimal(fee)
        data.monthly_fees[day[:7]] += Decimal(fee)
        recent.append((day, f"{LABELS[side]} · {ticker} · {quantity} шт. × {money(Decimal(price))} {currency}"))
    for _, kind, ticker, day, raw_amount, currency in payments:
        data = currencies[currency]
        amount = Decimal(raw_amount)
        if kind == "dividend":
            data.dividends += amount
            data.payments[day[:7]][0] += amount
        else:
            data.coupons += amount
            data.payments[day[:7]][1] += amount
        recent.append((day, f"{LABELS[kind]} · {ticker} · {money(amount)} {currency}"))

    recent.sort(key=lambda operation: operation[0], reverse=True)
    return PortfolioSummary(len(positions), dict(currencies), recent[:5], unknown_cost,
                            skipped_sales, estimate_dates, max(updates, default=None),
                            {(kind, ticker) for kind, ticker, _ in positions})


def dashboard_lines(summary: PortfolioSummary):
    yield "FinScope · Мой кабинет"
    yield f"Открытые позиции  {summary.positions}"
    if not summary.currencies:
        yield "Добавьте первую сделку или выплату, чтобы увидеть финансовые показатели."
    for currency, data in sorted(summary.currencies.items()):
        yield f"\n{currency}"
        yield f"Себестоимость открытых вложений  {money(data.cost)}"
        yield f"Результат по продажам  {money(data.realized, signed=True)}"
        yield f"Дивиденды  {money(data.dividends)}  ·  Купоны  {money(data.coupons)}"
        yield f"Уплаченные комиссии  {money(data.fees)}"
        yield f"Итог по продажам и выплатам  {money(data.closed_total, signed=True)}"
        if data.valued:
            yield f"Оценка по введённым ценам  {money(data.estimate)} · {data.valued} поз."
            if data.comparable:
                yield (f"Нереализованный результат  {money(data.unrealized, signed=True)}"
                       f" · {data.comparable} поз.")
            if data.comparable < data.valued:
                yield "Для части оценённых позиций нет сопоставимой себестоимости."
    if summary.estimate_dates:
        yield (f"\nОценено {len(summary.estimate_dates)} из {summary.positions} поз."
               f" · последняя дата оценки {max(summary.estimate_dates)}")
        yield f"Цены введены вручную · обновлено {summary.price_updated_at} UTC"
        if min(summary.estimate_dates) != max(summary.estimate_dates):
            yield f"Самая ранняя дата использованной цены  {min(summary.estimate_dates)}"
    if summary.unknown_cost:
        yield f"Без полной себестоимости  {summary.unknown_cost} поз."
    if summary.skipped_sales:
        yield f"Продаж вне расчёта из-за отсутствующей или несопоставимой себестоимости  {summary.skipped_sales}"
    if summary.recent:
        yield "\nПоследние операции"
        for day, operation in summary.recent:
            yield f"{day} · {operation}"
        yield f"Источник — личный журнал · последняя дата операции {summary.recent[0][0]}"


def analytics_lines(summary: PortfolioSummary):
    yield "Аналитика портфеля"
    if not summary.currencies:
        yield "Добавьте сделки или выплаты, чтобы появилась аналитика."
        return
    if summary.unknown_cost or summary.skipped_sales:
        yield (f"Без полной себестоимости: {summary.unknown_cost} поз."
               f" · продажи вне расчёта: {summary.skipped_sales}")
    for currency, data in sorted(summary.currencies.items()):
        yield f"\n{currency} · себестоимость {money(data.cost)} · комиссии {money(data.fees)}"
        for kind, cost in sorted(data.allocation.items()):
            share = f" · {money(cost / data.cost * 100)}%" if data.cost else ""
            yield f"{ASSETS[kind]}  {money(cost)}{share}"
        if data.holdings:
            yield "Открытые вложения по бумагам"
            for (kind, ticker), cost in sorted(data.holdings.items(), key=lambda item: -item[1]):
                yield f"{ticker} ({ASSETS[kind].lower()})  {money(cost)}"
        if data.instruments:
            yield "Реализованный результат по бумагам"
            for (kind, ticker), amount in sorted(data.instruments.items(), key=lambda item: -item[1]):
                yield f"{ticker} ({ASSETS[kind].lower()})  {money(amount, signed=True)}"
            closed = [(key, amount) for key, amount in data.instruments.items()
                      if key not in summary.open_keys]
            for label, entries in (
                ("Лидеры среди закрытых позиций", sorted(
                    (item for item in closed if item[1] > 0), key=lambda item: -item[1])),
                ("Наибольшие убытки среди закрытых позиций", sorted(
                    (item for item in closed if item[1] < 0), key=lambda item: item[1])),
            ):
                if entries:
                    yield label
                    for (kind, ticker), amount in entries[:5]:
                        yield f"{ticker} ({ASSETS[kind].lower()})  {money(amount, signed=True)}"
        if data.monthly:
            yield "\nРезультат по месяцам · ← убыток / прибыль →"
            scale = max(abs(amount) for amount in data.monthly.values())
            for month, amount in sorted(data.monthly.items(), reverse=True):
                width = max(1, round(abs(amount) / scale * 10)) if amount else 0
                bar = ("←" if amount < 0 else "→") + "█" * width if width else "·"
                yield f"{month}  {bar}  {money(amount, signed=True)}"
            yield "Результат продаж по годам"
            for year, amount in sorted(data.yearly.items(), reverse=True):
                yield f"{year}  {money(amount, signed=True)}"
        if data.monthly_fees:
            yield "Комиссии по месяцам"
            for month, fee in sorted(data.monthly_fees.items(), reverse=True):
                yield f"{month}  {money(fee)}"
        if data.payments:
            yield "Выплаты по месяцам"
            for month, (dividends, coupons) in sorted(data.payments.items(), reverse=True):
                yield f"{month}  Дивиденды {money(dividends)} · Купоны {money(coupons)}"
        if data.yearly or data.payments:
            annual_total = dict(data.yearly)
            for month, (dividends, coupons) in data.payments.items():
                year = month[:4]
                annual_total[year] = annual_total.get(year, ZERO) + dividends + coupons
            yield "Итог по годам с выплатами"
            for year, amount in sorted(annual_total.items(), reverse=True):
                yield f"{year}  {money(amount, signed=True)}"
    yield "\nВалюты показаны отдельно. Источник — личный журнал."
