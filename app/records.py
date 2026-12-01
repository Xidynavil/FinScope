import secrets
import sqlite3

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.dialogs import Form, LABELS, prompt
from app.keyboards import home_keyboard
from app.personal import PersonalStore
from app.financial_calendar import CalendarStore
from app.portfolio import JournalError, PortfolioStore

router = Router()


async def entries(store, user_id, kind):
    if kind == "event":
        return await CalendarStore(store.path).events(user_id)
    if kind == "goal":
        return await PersonalStore(store.path).goals(user_id)
    _, trades, payments = await store.journal(user_id)
    return trades if kind == "trade" else payments


@router.callback_query(F.data.startswith("manage_"))
async def manage(callback: CallbackQuery, state: FSMContext, portfolio_store: PortfolioStore):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    parts = callback.data.split("_")
    if len(parts) < 3 or parts[1] not in {"trade", "payment", "goal", "event"}:
        await callback.answer("Кнопка недействительна.", show_alert=True)
        return
    _, kind, action, *arguments = parts
    await callback.answer()
    try:
        rows = await entries(portfolio_store, callback.from_user.id, kind)
        if action == "list":
            page = int(arguments[0]) if arguments else 0
            if page < 0:
                return
            await state.clear()
            keyboard = []
            for row in rows[page * 8:page * 8 + 8]:
                label = str(row[6]) if kind == "goal" else f"{row[1]} · {row[3] if kind == 'trade' else row[2]}"
                keyboard.append([InlineKeyboardButton(text=f"#{row[0]} · {label}"[:60],
                                                     callback_data=f"manage_{kind}_open_{row[0]}")])
            navigation = []
            if page:
                navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"manage_{kind}_list_{page-1}"))
            if len(rows) > (page + 1) * 8:
                navigation.append(InlineKeyboardButton(text="Далее", callback_data=f"manage_{kind}_list_{page+1}"))
            if navigation:
                keyboard.append(navigation)
            keyboard.append([InlineKeyboardButton(text="Главное меню", callback_data="menu_home")])
            await message.answer("Выберите запись." if rows else "Записей пока нет.",
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
            return
        record_id = int(arguments[0])
        row = next((row for row in rows if row[0] == record_id), None)
        if row is None:
            await message.answer("Запись не найдена.", reply_markup=home_keyboard())
            return
        if action == "open":
            await state.clear()
            if kind == "trade":
                _, day, side, ticker, quantity, price, currency, fee, asset = row
                text = f"#{record_id} · {ticker} · {LABELS[side]}\n{day}\n{quantity} шт. × {price} {currency}\nКомиссия {fee} {currency}"
            elif kind == "payment":
                _, payment_kind, ticker, day, amount, currency = row
                text = f"Выплата #{record_id} · {ticker} · {LABELS[payment_kind]}\n{day} · {amount} {currency}"
            elif kind == "event":
                _, event_kind, ticker, day, amount, currency, _ = row
                text = f"Событие #{record_id} · {ticker}\nОжидается {day} · {amount} {currency}"
            else:
                _, goal_kind, target, current, currency, deadline, title, _ = row
                text = f"Цель #{record_id} · {title}\n{current} / {target} {currency}\nСрок {deadline}"
            await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Получено" if kind == "event" else "Исправить", callback_data=f"manage_{kind}_edit_{record_id}"),
                 InlineKeyboardButton(text="Удалить", callback_data=f"manage_{kind}_delete_{record_id}")],
                [InlineKeyboardButton(text="К списку", callback_data=f"manage_{kind}_list_0")],
            ]))
        elif action == "edit":
            await state.clear()
            if kind == "event":
                _, event_kind, ticker, day, amount, currency, _ = row
                await state.set_state(Form.input)
                await state.set_data(dict(flow="receive", index=0, last_message=0, event_id=record_id,
                                          answers=dict(ticker=ticker, currency=currency)))
                await prompt(message, state)
                return
            if kind == "trade":
                _, day, side, ticker, quantity, price, currency, fee, asset = row
                answers = dict(kind=asset, side=side, ticker=ticker, day=day, quantity=str(quantity),
                               price=price, currency=currency, fee=fee)
            elif kind == "payment":
                _, payment_kind, ticker, day, amount, currency = row
                answers = dict(kind=payment_kind, ticker=ticker, day=day, amount=amount, currency=currency)
            else:
                _, goal_kind, target, current, currency, deadline, title, _ = row
                answers = dict(kind=goal_kind, target=target, current=current, currency=currency,
                               deadline=deadline, title=title)
            await state.set_state(Form.input)
            await state.set_data(dict(flow=kind, index=0, answers=answers, last_message=0,
                                     editing=record_id, original=dict(answers)))
            await prompt(message, state)
        elif action == "delete":
            token = secrets.token_hex(6)
            await state.clear()
            await state.set_data(dict(deleting=(kind, record_id, token)))
            await message.answer("Удалить запись? Портфель и отчёты будут пересчитаны.",
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить удаление",
                                     callback_data=f"manage_{kind}_confirm_{record_id}_{token}"),
                InlineKeyboardButton(text="Отмена", callback_data=f"manage_{kind}_open_{record_id}"),
            ]]))
        elif action == "confirm":
            data = await state.get_data()
            token = arguments[1] if len(arguments) > 1 else ""
            if data.get("deleting") != (kind, record_id, token):
                await message.answer("Подтверждение устарело.")
                return
            if kind == "trade":
                await portfolio_store.change_trade(callback.from_user.id, record_id)
            elif kind == "payment":
                await portfolio_store.change_payment(callback.from_user.id, record_id)
            elif kind == "event":
                await CalendarStore(portfolio_store.path).remove(callback.from_user.id, record_id)
            else:
                await PersonalStore(portfolio_store.path).remove_goal(callback.from_user.id, record_id)
            await state.clear()
            await message.answer("Запись удалена.", reply_markup=home_keyboard())
    except JournalError as error:
        await message.answer(str(error), reply_markup=home_keyboard())
    except (ValueError, IndexError):
        await message.answer("Проверьте запись и повторите действие.")
    except sqlite3.Error:
        await message.answer("Не удалось изменить запись. Попробуйте позже.")
