import logging
import sqlite3

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.keyboards import home_keyboard
from app.personal import PersonalStore
from app.portfolio import JournalError, PortfolioStore

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
HELP = (
    "Личные данные\n\n"
    "/export_data — выгрузить записи в JSON\n"
    "/delete_data — удалить записи после подтверждения\n\n"
    "FinScope хранит Telegram ID, введённые операции, оценки, цели и календарь. "
    "Файлы импорта обрабатываются в памяти; строки предпросмотра временно сохраняются в базе. "
    "Экспорт отправляется вам через Telegram. Доступ к базе и резервным копиям имеет оператор сервиса. "
    "Рыночные данные по умолчанию отключены.\n"
    "Удаление очищает рабочую базу. Ранее созданные резервные копии удаляются оператором "
    "по принятому сроку хранения."
)


@router.message(Command("privacy"))
async def privacy(message: Message):
    await message.answer(HELP, reply_markup=home_keyboard())


@router.callback_query(F.data == "menu_privacy")
async def privacy_menu(callback: CallbackQuery):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    await privacy(callback.message)


@router.message(Command("export_data", "delete_data"))
async def personal_command(message: Message, portfolio_store: PortfolioStore):
    store = PersonalStore(portfolio_store.path)
    try:
        if (message.text or "").split()[0].split("@")[0].lower() == "/export_data":
            data = await store.export(message.from_user.id)
            if len(data) > 45_000_000:
                await message.answer("Экспорт слишком велик для отправки. Обратитесь к оператору.")
                return
            await message.answer_document(BufferedInputFile(data, "finscope-personal.json"),
                                          caption="Личные данные FinScope. Храните файл в безопасном месте.")
            return
        token = await store.deletion_token(message.from_user.id)
    except sqlite3.Error:
        logging.warning("Ошибка подготовки личных данных")
        await message.answer("Не удалось обработать запрос. Попробуйте позже.")
        return
    await message.answer(
        "Удалить портфель, сделки, выплаты, цели, оценки, календарь и настройки? "
        "Восстановление из интерфейса недоступно. Сначала можно сохранить /export_data. "
        "Подтверждение действует 10 минут.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Удалить мои данные", callback_data=f"privacy_delete_{token}"),
            InlineKeyboardButton(text="Отменить", callback_data=f"privacy_cancel_{token}"),
        ]]))


@router.callback_query(F.data.startswith("privacy_delete_") | F.data.startswith("privacy_cancel_"))
async def confirm_deletion(callback: CallbackQuery, portfolio_store: PortfolioStore):
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await callback.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    await callback.answer()
    _, action, token = callback.data.split("_", 2)
    store = PersonalStore(portfolio_store.path)
    try:
        if action == "cancel":
            await store._query("DELETE FROM privacy_confirmations WHERE user_id=? AND token=?",
                               (callback.from_user.id, token))
            text = "Удаление отменено."
        else:
            await store.delete(callback.from_user.id, token)
            text = "Личные данные удалены из рабочей базы."
    except JournalError as error:
        text = str(error)
    except sqlite3.Error:
        logging.warning("Ошибка удаления данных")
        text = "Не удалось удалить данные. Повторите запрос позже."
    await message.answer(text, reply_markup=home_keyboard())
