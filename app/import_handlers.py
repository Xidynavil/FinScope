import io
import logging
import sqlite3

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.imports import COLUMNS, MAX_BYTES, finish_import, prepare_import
from app.keyboards import home_keyboard
from app.portfolio import JournalError, PortfolioStore
from app.xlsx_import import make_template

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
HELP = (
    "Импорт FinScope CSV / XLSX v1\n\n"
    "Отправьте CSV или XLSX до 1 МБ и 1000 строк в формате шаблона. "
    "Бот покажет предпросмотр. Подтверждение действует 30 минут.\n"
    "source — постоянное имя брокера и счёта; operation_id — уникальный ID операции. "
    "Используйте те же значения при повторной загрузке.\n"
    "Для облигаций price — денежная цена с НКД за бумагу, fee — комиссия всей сделки. "
    "amount — вся полученная выплата. Даты в формате ГГГГ-ММ-ДД.\n"
    "Автоматического распознавания оригинальных отчётов брокеров пока нет."
)


@router.message(Command("import"))
async def import_help(message: Message):
    await message.answer(HELP, reply_markup=home_keyboard())
    example = ";".join(COLUMNS) + "\n" + (
        "demo-account;trade-1;buy;stock;SBER;2026-11-01;10;100;RUB;5;\n"
        "demo-account;payment-1;dividend;stock;SBER;2026-11-02;;;RUB;;30\n"
    )
    await message.answer_document(BufferedInputFile(example.encode("utf-8-sig"), "finscope-template.csv"),
                                  caption="Шаблон с демонстрационными строками. Замените их своими операциями.")


    await message.answer_document(BufferedInputFile(make_template(), "finscope-template.xlsx"),
                                  caption="Шаблон Excel. Даты вводите текстом ГГГГ-ММ-ДД, формулы замените значениями.")


@router.callback_query(F.data == "menu_import")
async def import_menu(callback: CallbackQuery):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await import_help(callback.message)


@router.message(F.document)
async def import_document(message: Message, bot: Bot, portfolio_store: PortfolioStore):
    document = message.document
    if not (document.file_name or "").lower().endswith((".csv", ".xlsx")):
        await message.answer("Поддерживаются CSV и XLSX FinScope v1. Получите шаблон через /import.")
        return
    if document.file_size is None or document.file_size > MAX_BYTES:
        await message.answer("Файл должен быть не больше 1 МБ.")
        return
    try:
        with io.BytesIO() as buffer:
            await bot.download(document, destination=buffer)
            token, operations, added, skipped = await prepare_import(
                portfolio_store, message.from_user.id, buffer.getvalue(), filename=document.file_name
            )
    except (ValueError, JournalError) as error:
        await message.answer(f"Импорт не выполнен. {error}")
        return
    except (TelegramAPIError, OSError, sqlite3.Error):
        logging.warning("Не удалось подготовить импорт")
        await message.answer("Не удалось обработать файл. Повторите загрузку позже.")
        return
    lines = [f"Предпросмотр · {len(operations)} строк",
             f"Будет добавлено: {added} · Повторов пропущено: {skipped}"]
    for operation in operations[:5]:
        details = operation["details"]
        lines.append(f"{operation['type']} · {operation['ticker']} · " + " · ".join(map(str, details)))
    if len(operations) > 5:
        lines.append(f"Ещё строк: {len(operations) - 5}")
    lines.append("При подтверждении проверка повторится по текущему состоянию портфеля.")
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Подтвердить", callback_data=f"import_yes_{token}"),
        InlineKeyboardButton(text="Отменить", callback_data=f"import_no_{token}"),
    ]]))


@router.callback_query(F.data.startswith("import_yes_") | F.data.startswith("import_no_"))
async def import_confirm(callback: CallbackQuery, portfolio_store: PortfolioStore):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    _, action, token = callback.data.split("_", 2)
    try:
        added, skipped = await finish_import(portfolio_store, callback.from_user.id, token, action == "yes")
        text = f"Импорт завершён. Добавлено: {added} · Пропущено повторов: {skipped}" if action == "yes" else "Импорт отменён."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.warning("Ошибка записи импорта")
        text = "Не удалось записать импорт. Повторите подтверждение позже."
    await message.answer(text, reply_markup=home_keyboard())
