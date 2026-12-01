import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date
from app.financial_calendar import CalendarStore
from app.planning import bond_scenario

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.insight_handlers import show_insights
from app.keyboards import main_keyboard
from app.moex import TICKER_PATTERN
from app.personal import PersonalStore
from app.planning_handlers import today
from app.portfolio import JournalError, PortfolioStore
from app.portfolio_handlers import parse_money, parse_payment, parse_trade, validate_date


class Form(StatesGroup):
    input = State()


@dataclass(frozen=True)
class Field:
    key: str
    prompt: str
    choices: tuple[tuple[str, str], ...] = ()


CURRENCY = Field("currency", "Выберите валюту или введите код из трёх латинских букв.",
                 (("RUB", "RUB"), ("USD", "USD"), ("EUR", "EUR")))
DAY = Field("day", "Введите дату операции: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ.", (("Сегодня", "today"),))
FORMS = {
    "trade": (
        Field("kind", "Что добавляем?", (("Акция", "stock"), ("Облигация", "bond"))),
        Field("side", "Выберите операцию.", (("Покупка", "buy"), ("Продажа", "sell"))),
        Field("ticker", "Введите код бумаги из портфеля, например SBER или SU26238RMFS4."),
        DAY,
        Field("quantity", "Сколько бумаг? Введите целое положительное количество."),
        Field("price", "Цена за одну бумагу в валюте сделки. Для облигаций включите НКД."),
        CURRENCY,
        Field("fee", "Комиссия за всю сделку в той же валюте.", (("Без комиссии", "0"),)),
    ),
    "payment": (
        Field("kind", "Какая выплата получена?", (("Дивиденды", "dividend"), ("Купон", "coupon"))),
        Field("ticker", "Введите код бумаги из портфеля."),
        DAY,
        Field("amount", "Введите всю фактически полученную сумму."),
        CURRENCY,
    ),
    "goal": (
        Field("kind", "Что хотите достичь?", (("Сумма капитала", "capital"), ("Доход за год", "income"))),
        Field("title", "Как назвать цель? До 80 символов."),
        Field("target", "Введите целевую сумму. Для доходной цели — желаемый доход за год."),
        Field("current", "Введите текущую сумму. Для доходной цели — текущий доход за год."),
        CURRENCY,
        Field("deadline", "К какому сроку? Введите будущую дату: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ."),
    ),
}
FORMS["opening"] = (
    FORMS["trade"][0], FORMS["trade"][2], FORMS["trade"][4],
    Field("unit_cost", "Себестоимость за одну бумагу с комиссиями и НКД. Если неизвестна, нажмите кнопку.",
          (("Неизвестна", "unknown"),)), CURRENCY,
)
FORMS["event"] = (
    FORMS["payment"][0], FORMS["payment"][1],
    Field("event_date", "Ожидаемая дата выплаты: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ."),
    Field("amount", "Ожидаемая сумма за всю выплату."), CURRENCY,
)
FORMS["receive"] = (DAY, Field("amount", "Фактически полученная сумма за всю выплату."))
FORMS["calculator"] = (
    Field("face", "Номинал одной облигации."),
    Field("percent", "Чистая цена в процентах от номинала, например 95."),
    Field("accrued", "НКД при покупке.", (("Ноль", "0"),)),
    Field("coupon", "Фиксированная сумма одного купона.", (("Без купонов", "0"),)),
    Field("frequency", "Число купонов в год.", (("1", "1"), ("2", "2"), ("4", "4"), ("12", "12"))),
    Field("purchased", "Дата покупки: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ.", (("Сегодня", "today"),)),
    Field("maturity", "Дата погашения всего номинала: ГГГГ-ММ-ДД или ДД.ММ.ГГГГ."),
    Field("fee", "Комиссия покупки одной облигации.", (("Без комиссии", "0"),)),
    CURRENCY,
    Field("dates", "Все будущие даты купонов через запятую, ГГГГ-ММ-ДД. Для бескупонной бумаги — «-»."),
)
TITLES = {"trade": "Новая сделка", "payment": "Полученная выплата", "goal": "Новая цель",
          "opening": "Начальный остаток", "event": "Ожидаемая выплата", "calculator": "Калькулятор облигаций", "receive": "Подтверждение выплаты"}
LABELS = {"stock": "Акция", "bond": "Облигация", "buy": "Покупка", "sell": "Продажа",
          "dividend": "Дивиденды", "coupon": "Купон", "capital": "Капитал", "income": "Доход за год"}
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)


class ClearDialogOnNavigation(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery) and not (event.data or "").startswith(("form_", "new_", "manage_")):
            state = data.get("state")
            if state is not None:
                await state.clear()
        return await handler(event, data)


def validate(field: Field, raw: str) -> str:
    value = raw.strip()
    key = field.key
    if key == "kind" or key == "side":
        if value not in {choice for _, choice in field.choices}:
            raise ValueError("Выберите вариант кнопкой.")
    elif key == "ticker":
        value = value.upper()
        if not TICKER_PATTERN.fullmatch(value):
            raise ValueError("Код: до 20 латинских букв, цифр, дефисов или подчёркиваний.")
    elif key in {"day", "deadline", "event_date", "purchased", "maturity"}:
        if value == "today":
            value = today().isoformat()
        if re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
            day, month, year = value.split(".")
            value = f"{year}-{month}-{day}"
        try:
            validate_date(value)
        except ValueError:
            raise ValueError("Введите существующую дату в формате ГГГГ-ММ-ДД или ДД.ММ.ГГГГ.") from None
        if key == "deadline" and value <= today().isoformat():
            raise ValueError("Срок цели должен быть в будущем.")
        if key == "event_date" and value < today().isoformat():
            raise ValueError("Для ожидаемого события укажите сегодняшнюю или будущую дату.")
        if key == "day" and value > today().isoformat():
            raise ValueError("Для операции укажите сегодняшнюю или прошедшую дату.")
    elif key == "frequency":
        if value not in {"1", "2", "4", "12"}:
            raise ValueError("Выберите частоту кнопкой.")
    elif key == "dates":
        if value != "-":
            dates = value.split(",")
            if len(dates) > 120:
                raise ValueError("Допускается до 120 дат.")
            for day in dates:
                try:
                    validate_date(day.strip())
                except ValueError:
                    raise ValueError("Введите даты ГГГГ-ММ-ДД через запятую.") from None
            value = ",".join(day.strip() for day in dates)
    elif key == "unit_cost" and value == "unknown":
        return value
    elif key == "currency":
        value = value.upper()
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("Введите валюту, например RUB, USD или EUR.")
    elif key == "quantity":
        if not re.fullmatch(r"[0-9]{1,12}", value) or int(value) == 0:
            raise ValueError("Нужно целое положительное количество, до 12 цифр.")
        value = str(int(value))
    elif key == "title":
        if not 1 <= len(value) <= 80 or any(ord(character) < 32 for character in value):
            raise ValueError("Название должно содержать от 1 до 80 символов в одной строке.")
    else:
        number = parse_money(value)
        if key not in {"fee", "current", "accrued", "coupon", "unit_cost"} and number <= 0:
            raise ValueError("Сумма должна быть больше нуля.")
        value = format(number, "f")
    return value


def preview(flow: str, answers: dict) -> str:
    currency = answers["currency"]
    if flow == "opening":
        return f"{answers['ticker']} · {answers['quantity']} шт.\nСебестоимость {answers['unit_cost']} {currency}/шт."
    if flow == "receive":
        return f"{answers['ticker']} · получено {answers['day']}: {answers['amount']} {currency}"
    if flow == "event":
        return f"{LABELS[answers['kind']]} · {answers['ticker']}\nОжидается {answers['event_date']}: {answers['amount']} {currency}"
    if flow == "calculator":
        return ("Фиксированный купон, номинал погашается в конце срока.\n" +
                "\n".join(f"{field.prompt.split('.')[0]}: {answers[field.key]}" for field in FORMS[flow]))
    if flow == "trade":
        return (f"{LABELS[answers['kind']]} · {answers['ticker']} · {LABELS[answers['side']]}\n"
                f"Дата {answers['day']}\n{answers['quantity']} шт. × {answers['price']} {currency}\n"
                f"Комиссия {answers['fee']} {currency}")
    if flow == "payment":
        return (f"{LABELS[answers['kind']]} · {answers['ticker']}\nДата {answers['day']}\n"
                f"Получено {answers['amount']} {currency}")
    return (f"{answers['title']} · {LABELS[answers['kind']]}\n"
            f"Цель {answers['target']} {currency} · сейчас {answers['current']} {currency}\n"
            f"Срок {answers['deadline']}")


async def prompt(message: Message, state: FSMContext, *, error: str | None = None):
    data = await state.get_data()
    flow, index = data["flow"], data["index"]
    fields = FORMS[flow]
    token = secrets.token_hex(6)
    await state.update_data(token=token)
    rows = []
    text = TITLES[flow]
    if index < len(fields):
        field = fields[index]
        text += f" · шаг {index + 1} из {len(fields)}\n\n{field.prompt}"
        previous = data["answers"].get(field.key)
        if previous is not None:
            text += f"\nТекущее значение: {LABELS.get(previous, previous)}"
            rows.append([InlineKeyboardButton(text="Оставить значение", callback_data=f"form_{token}_keep")])
        rows.extend([[InlineKeyboardButton(text=label, callback_data=f"form_{token}_{value}")]
                     for label, value in field.choices])
    else:
        text += "\n\n" + preview(flow, data["answers"]) + "\n\nСохранить запись?"
        rows.append([InlineKeyboardButton(text="Рассчитать" if flow == "calculator" else "Сохранить", callback_data=f"form_{token}_save")])
    if error:
        text += f"\n\n{error}"
    navigation = [InlineKeyboardButton(text="Отмена", callback_data=f"form_{token}_cancel")]
    if index:
        navigation.insert(0, InlineKeyboardButton(text="Назад", callback_data=f"form_{token}_back"))
    rows.append(navigation)
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.in_({"new_trade", "new_payment", "new_goal", "new_opening", "new_event", "new_calculator"}))
async def begin(callback: CallbackQuery, state: FSMContext):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.set_state(Form.input)
    await state.set_data(dict(flow=callback.data.removeprefix("new_"), index=0, answers={},
                             last_message=0))
    await prompt(callback.message, state)


async def accept(message: Message, state: FSMContext, raw: str):
    data = await state.get_data()
    fields = FORMS[data["flow"]]
    if data["index"] >= len(fields):
        await prompt(message, state, error="Проверьте запись и нажмите «Сохранить».")
        return
    field = fields[data["index"]]
    try:
        value = validate(field, raw)
    except ValueError as error:
        reason = str(error) if str(error) else "Проверьте формат значения и повторите ввод."
        await prompt(message, state, error=reason)
        return
    answers = dict(data["answers"])
    answers[field.key] = value
    await state.update_data(index=data["index"] + 1, answers=answers)
    await prompt(message, state)


@router.message(Form.input)
async def input_value(message: Message, state: FSMContext, portfolio_store: PortfolioStore,
                      market_enabled: bool = False):
    text = message.text or ""
    command = text.split("@", 1)[0].split(" ", 1)[0].lower()
    if command in {"/cancel", "/start"}:
        await state.clear()
        if command == "/start":
            await show_insights(message, portfolio_store, message.from_user.id, market_enabled=market_enabled)
        else:
            await message.answer("Ввод отменён.", reply_markup=main_keyboard(market_enabled))
        return
    if text.startswith("/"):
        await prompt(message, state, error="Завершите ввод или нажмите «Отмена», чтобы перейти к командам.")
        return
    data = await state.get_data()
    if message.message_id <= data["last_message"]:
        return
    await state.update_data(last_message=message.message_id)
    if not text:
        await prompt(message, state, error="Введите значение текстом или выберите кнопку.")
        return
    await accept(message, state, text)


async def save(store: PortfolioStore, user_id: int, message_id: int, data: dict) -> str:
    answers = data["answers"]
    if data["flow"] == "receive":
        payment_id = await CalendarStore(store.path).receive(user_id, data["event_id"],
                                                             answers["day"], answers["amount"])
        return f"Получение записано. Выплата #{payment_id} добавлена в журнал."
    if data["flow"] == "opening":
        cost = None if answers["unit_cost"] == "unknown" else answers["unit_cost"]
        await store.opening(user_id, answers["kind"], answers["ticker"], int(answers["quantity"]),
                            cost, answers["currency"] if cost is not None else None)
        return "Начальный остаток сохранён. Портфель пересчитан."
    if data["flow"] == "event":
        details = tuple(answers[key] for key in ("kind", "ticker", "event_date", "amount", "currency"))
        event_id = await CalendarStore(store.path).add(user_id, details, message_id)
        return f"Событие #{event_id} сохранено." if event_id else "Событие уже сохранено."
    if data["flow"] == "calculator":
        result = bond_scenario(
            *(parse_money(answers[key]) for key in ("face", "percent", "accrued", "coupon")),
            int(answers["frequency"]), date.fromisoformat(answers["purchased"]),
            date.fromisoformat(answers["maturity"]), parse_money(answers["fee"]),
            [] if answers["dates"] == "-" else [date.fromisoformat(day) for day in answers["dates"].split(",")])
        currency = answers["currency"]
        return (f"Затраты {result['cost']:.2f} {currency}\nКупоны {result['coupons']:.2f} {currency}\n"
                f"Результат до налогов {result['profit']:+.2f} {currency}\n"
                f"Эффективная доходность ACT/365: {result['yield_rate'] * 100:.2f}% в год.\n"
                "Расчёт по введённому графику предполагает выплаты в срок. Налоги не учтены.\n" +
                "\n".join(f"{day}: {amount:.2f} {currency}" for day, amount in result["flows"][:12]) +
                (f"\nВсего потоков: {len(result['flows'])}." if len(result["flows"]) > 12 else ""))
    editing = data.get("editing")
    if editing:
        if data["flow"] == "trade":
            if any(answers[key] != data["original"][key] for key in ("kind", "ticker")):
                raise JournalError("Сохраните исходный тип и код бумаги при исправлении сделки.")
            details = parse_trade([answers[key] for key in ("day", "side", "quantity", "price", "currency", "fee")])
            await store.change_trade(user_id, editing, details)
        elif data["flow"] == "payment":
            details = parse_payment([answers[key] for key in ("kind", "ticker", "day", "amount", "currency")])
            if not await store.change_payment(user_id, editing, details):
                raise JournalError("Выплата не найдена.")
        else:
            if answers["deadline"] <= today().isoformat():
                raise JournalError("Укажите будущий срок цели.")
            changed = await store._query("""
                UPDATE goals SET kind=?,target=?,current=?,currency=?,deadline=?,title=?,
                    updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND id=? RETURNING id
            """, (*(answers[key] for key in ("kind", "target", "current", "currency", "deadline", "title")),
                  user_id, editing))
            if not changed:
                raise JournalError("Цель не найдена.")
        return f"Запись #{editing} исправлена."
    if data["flow"] == "trade":
        details = parse_trade([answers[key] for key in ("day", "side", "quantity", "price", "currency", "fee")])
        record_id, balance = await store.add_trade(user_id, answers["kind"], answers["ticker"],
                                                   details, message_id=message_id)
        return f"Сделка #{record_id} сохранена. Остаток {answers['ticker']}: {balance} шт."
    if data["flow"] == "payment":
        details = parse_payment([answers[key] for key in ("kind", "ticker", "day", "amount", "currency")])
        record_id = await store.add_payment(user_id, details, message_id=message_id)
        return f"Выплата #{record_id} сохранена."
    validate_date(answers["deadline"])
    if answers["deadline"] <= today().isoformat():
        raise JournalError("Срок цели уже наступил. Вернитесь назад и укажите новую дату.")
    record_id = await PersonalStore(store.path).add_goal(user_id, tuple(
        answers[key] for key in ("kind", "target", "current", "currency", "deadline", "title")
    ), message_id)
    return f"Цель #{record_id} сохранена." if record_id else "Эта цель уже сохранена."


@router.callback_query(F.data.startswith("form_"))
async def button(callback: CallbackQuery, state: FSMContext, portfolio_store: PortfolioStore,
                 market_enabled: bool = False):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    data = await state.get_data()
    parts = callback.data.split("_", 2)
    if len(parts) != 3:
        await callback.answer("Кнопка недействительна.", show_alert=True)
        return
    _, token, action = parts
    if await state.get_state() != Form.input.state or token != data.get("token"):
        await callback.answer("Эта кнопка устарела. Используйте последний шаг.", show_alert=True)
        return
    await callback.answer()
    if action == "cancel":
        await state.clear()
        await callback.message.answer("Ввод отменён.", reply_markup=main_keyboard(market_enabled))
    elif action == "back":
        await state.update_data(index=max(0, data["index"] - 1))
        await prompt(callback.message, state)
    elif action == "save":
        if data["index"] != len(FORMS[data["flow"]]):
            return
        try:
            text = await save(portfolio_store, callback.from_user.id, callback.message.message_id, data)
        except (JournalError, ValueError, ArithmeticError) as error:
            await prompt(callback.message, state, error=str(error))
            return
        except sqlite3.Error:
            await prompt(callback.message, state, error="Не удалось сохранить запись. Попробуйте ещё раз.")
            return
        await state.clear()
        await callback.message.answer(text, reply_markup=main_keyboard(market_enabled))
    elif action == "keep":
        fields = FORMS[data["flow"]]
        if data["index"] < len(fields):
            previous = data["answers"].get(fields[data["index"]].key)
            if previous is not None:
                await accept(callback.message, state, previous)
    else:
        fields = FORMS[data["flow"]]
        if data["index"] < len(fields) and action in {value for _, value in fields[data["index"]].choices}:
            await accept(callback.message, state, action)
