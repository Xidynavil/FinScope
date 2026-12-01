import logging
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, Message

from app.insights import money
from app.keyboards import home_keyboard
from app.personal import PersonalStore
from app.planning import bond_scenario, months_until, required_monthly
from app.portfolio import PortfolioStore
from app.portfolio_handlers import parse_money, parse_record_id, validate_date

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
BOND_HELP = (
    "Калькулятор фиксированной облигации · на одну бумагу\n\n"
    "/bond_calc 1000 95 12 40 2 2026-11-19 2027-11-19 1 RUB 2027-05-19,2027-11-19\n\n"
    "Порядок: номинал, чистая цена в % от номинала, НКД, купон за выплату, "
    "частота в год (1/2/4/12), дата покупки, погашение, комиссия, валюта, "
    "все будущие даты купонов через запятую. Для бескупонной бумаги укажите купон 0 и даты «-».\n"
    "Сравнить две цены: /bond_compare с теми же полями, заменив цену на 95|97.\n"
    "Только фиксированный известный купон и возврат всего номинала при погашении. "
    "Введите полный будущий график. Налоги не учитываются."
)
GOAL_HELP = (
    "Цели\n\n"
    "/goal_add capital 1000000 100000 RUB 2028-11-19 Мой капитал\n"
    "Для цели по годовому доходу используйте income: target и current — доход за год.\n"
    "/goal_progress 1 150000 — текущий капитал или годовой доход\n"
    "/goal_plan 1 8 — сценарий с предполагаемой эффективной доходностью 8% в год\n"
    "Для income добавьте предполагаемую годовую доходность выплат: /goal_plan 1 8 5\n"
    "/goal_remove 1 — удалить цель\n"
    "Прогресс задаётся вручную, расчётный сценарий не гарантирует результат."
)


def today() -> date:
    return datetime.now(ZoneInfo("Europe/Moscow")).date()


async def pages(message: Message, lines: list[str]):
    page = ""
    for line in lines:
        if len(page) + len(line) + 1 > 3500:
            await message.answer(page)
            page = ""
        page = f"{page}\n{line}" if page else line
    await message.answer(page, reply_markup=home_keyboard())


@router.callback_query(F.data.in_({"menu_bond_calc", "menu_goals"}))
async def planning_menu(callback: CallbackQuery, portfolio_store: PortfolioStore):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    if callback.data == "menu_bond_calc":
        await callback.message.answer(BOND_HELP, reply_markup=home_keyboard())
    else:
        await show_goals(callback.message, portfolio_store, callback.from_user.id)


@router.message(Command("bond_calc", "bond_compare"))
async def calculate_bond(message: Message, command: CommandObject):
    try:
        face, prices, accrued, coupon, frequency, bought, maturity, fee, currency, dates = (command.args or "").split()
        validate_date(bought)
        validate_date(maturity)
        currency = currency.upper()
        if not re.fullmatch(r"[A-Z]{3}", currency) or frequency not in {"1", "2", "4", "12"}:
            raise ValueError
        purchase, end = date.fromisoformat(bought), date.fromisoformat(maturity)
        days = [] if dates == "-" else dates.split(",")
        for day in days:
            validate_date(day)
        dates = [date.fromisoformat(day) for day in days]
        alternatives = prices.split("|")
        expected = 2 if command.command.lower() == "bond_compare" else 1
        if len(alternatives) != expected:
            raise ValueError
        results = [(price, bond_scenario(
            parse_money(face), parse_money(price), parse_money(accrued), parse_money(coupon),
            int(frequency), purchase, end, parse_money(fee), dates)) for price in alternatives]
    except (ValueError, ArithmeticError):
        await message.answer(BOND_HELP, reply_markup=home_keyboard())
        return
    lines = ["Облигационный расчёт · данные пользователя"]
    for price, result in results:
        lines.extend([f"\nЦена {price}% · затраты {money(result['cost'])} {currency}",
                      f"Купоны до погашения {money(result['coupons'])} {currency}",
                      f"Результат до налогов {money(result['profit'], signed=True)} {currency}",
                      f"Эффективная доходность ACT/365 {money(result['yield_rate'] * 100)}% в год"])
    lines.extend(["\nБудущие потоки на бумагу", *[
        f"{day}: {money(amount)} {currency}" for day, amount in results[0][1]["flows"]
    ], "Источник — введённые параметры. Частота справочная, расчёт использует все перечисленные даты. "
       "Предполагаются выплата купонов и номинала в срок."])
    await pages(message, lines)


async def show_goals(message: Message, store: PortfolioStore, user_id: int):
    try:
        goals = await PersonalStore(store.path).goals(user_id)
    except sqlite3.Error:
        await message.answer("Не удалось открыть цели. Попробуйте позже.")
        return
    lines = ["Мои цели"]
    for goal_id, kind, target, current, currency, deadline, title, updated in goals:
        target, current = Decimal(target), Decimal(current)
        label = "Капитал" if kind == "capital" else "Доход за год"
        lines.extend([f"\n#{goal_id} · {title}",
                      f"{label}: {money(current)} / {money(target)} {currency} · {money(current / target * 100)}%",
                      f"Срок {deadline} · обновлено {updated} UTC · ручной ввод"])
    if not goals:
        lines.append("Создайте цель, чтобы рассчитать план пополнений.")
    lines.append(GOAL_HELP)
    await pages(message, lines)


@router.message(Command("goals"))
async def goals_command(message: Message, portfolio_store: PortfolioStore):
    await show_goals(message, portfolio_store, message.from_user.id)


@router.message(Command("goal_add", "goal_progress", "goal_remove", "goal_plan"))
async def manage_goal(message: Message, command: CommandObject, portfolio_store: PortfolioStore):
    action = command.command.lower()
    store = PersonalStore(portfolio_store.path)
    try:
        if action == "goal_add":
            kind, target, current, currency, deadline, title = (command.args or "").split(maxsplit=5)
            target, current = parse_money(target), parse_money(current)
            currency = currency.upper()
            validate_date(deadline)
            if (kind not in {"capital", "income"} or target <= 0 or date.fromisoformat(deadline) <= today()
                    or not re.fullmatch(r"[A-Z]{3}", currency) or not 1 <= len(title) <= 80):
                raise ValueError
            goal_id = await store.add_goal(message.from_user.id,
                (kind, str(target), str(current), currency, deadline, title), message.message_id)
            response = f"Цель #{goal_id} сохранена." if goal_id else "Это сообщение уже обработано."
        else:
            raw_id, *fields = (command.args or "").split()
            goal_id = parse_record_id(raw_id)
            if action == "goal_progress":
                amount, = fields
                changed = await store.progress(message.from_user.id, goal_id, str(parse_money(amount)))
                response = "Прогресс обновлён." if changed else "Цель не найдена."
            elif action == "goal_remove":
                if fields:
                    raise ValueError
                changed = await store.remove_goal(message.from_user.id, goal_id)
                response = "Цель удалена." if changed else "Цель не найдена."
            else:
                return await goal_plan(message, store, goal_id, fields)
    except ValueError:
        response = GOAL_HELP
    except sqlite3.Error:
        logging.warning("Ошибка изменения целей")
        response = "Не удалось изменить цель. Попробуйте позже."
    await message.answer(response, reply_markup=home_keyboard())


async def goal_plan(message: Message, store: PersonalStore, goal_id: int, fields: list[str]):
    goals = await store.goals(message.from_user.id)
    goal = next((row for row in goals if row[0] == goal_id), None)
    if goal is None:
        await message.answer("Цель не найдена.")
        return
    _, kind, target, current, currency, deadline, _, _ = goal
    if len(fields) != (2 if kind == "income" else 1):
        raise ValueError
    raw_rate = fields[0]
    negative = raw_rate.startswith("-")
    rate = parse_money(raw_rate[1:] if negative else raw_rate) / 100
    if negative:
        rate = -rate
    target, current = Decimal(target), Decimal(current)
    assumption = ""
    if kind == "income":
        income_yield = parse_money(fields[1]) / 100
        if not 0 < income_yield <= 1:
            raise ValueError
        target, current = target / income_yield, current / income_yield
        assumption = f"\nКапитал оценён при доходности выплат {money(income_yield * 100)}% в год."
    months = months_until(today(), date.fromisoformat(deadline))
    if months < 1:
        await message.answer("До срока осталось меньше полного месяца. Обновите цель или срок.")
        return
    monthly = required_monthly(target, current, rate, months)
    monthly = monthly.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    await message.answer(
        f"Сценарий цели #{goal_id}\nСрок: {months} мес.\n"
        f"Пополнение в конце каждого месяца: {money(monthly)} {currency}\n"
        f"Предполагаемая эффективная доходность: {money(rate * 100)}% в год."
        f"{assumption}\nСценарий без налогов и комиссий, результат не гарантирован.",
        reply_markup=home_keyboard())
