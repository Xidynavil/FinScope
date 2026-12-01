"""Deterministic calculations based exclusively on user inputs."""
from datetime import date
from decimal import Decimal, localcontext


def bond_scenario(face: Decimal, price_percent: Decimal, accrued: Decimal, coupon: Decimal,
                  frequency: int, purchased: date, maturity: date, fee: Decimal,
                  payment_dates: list[date]) -> dict:
    if (face <= 0 or price_percent <= 0 or accrued < 0 or coupon < 0 or fee < 0
            or frequency not in (1, 2, 4, 12) or maturity <= purchased
            or payment_dates != sorted(set(payment_dates))
            or any(day <= purchased or day > maturity for day in payment_dates)
            or len(payment_dates) > 600 or (coupon > 0 and not payment_dates)
            or (coupon == 0 and payment_dates)):
        raise ValueError("Проверьте номинал, суммы, даты и частоту выплат.")
    cost = face * price_percent / 100 + accrued + fee
    flows = [(day, coupon) for day in payment_dates]
    if flows and flows[-1][0] == maturity:
        flows[-1] = maturity, flows[-1][1] + face
    else:
        flows.append((maturity, face))
    with localcontext() as context:
        context.prec = 40
        times = [(Decimal((day - purchased).days) / 365, value) for day, value in flows]
        def npv(rate: Decimal) -> Decimal:
            return sum(value / ((1 + rate) ** years) for years, value in times) - cost
        low, high = Decimal("-0.999999"), Decimal("1000000")
        if npv(low) < 0 or npv(high) > 0:
            raise ValueError("Доходность вне поддерживаемого диапазона.")
        for _ in range(180):
            middle = (low + high) / 2
            if npv(middle) > 0:
                low = middle
            else:
                high = middle
        rate = +(low + high) / 2
    return dict(cost=cost, coupons=coupon * len(payment_dates), flows=flows, yield_rate=rate,
                profit=sum(value for _, value in flows) - cost)


def months_until(today: date, deadline: date) -> int:
    return (deadline.year - today.year) * 12 + deadline.month - today.month - (deadline.day < today.day)


def required_monthly(target: Decimal, current: Decimal, annual_return: Decimal, months: int) -> Decimal:
    if target <= 0 or current < 0 or months < 1 or not Decimal("-0.99") <= annual_return <= 10:
        raise ValueError("Проверьте суммы, срок и предполагаемую доходность.")
    with localcontext() as context:
        context.prec = 40
        monthly = (1 + annual_return) ** (Decimal(1) / 12) - 1
        growth = (1 + monthly) ** months
        factor = Decimal(months) if monthly == 0 else (growth - 1) / monthly
        return max(Decimal(0), (target - current * growth) / factor)
