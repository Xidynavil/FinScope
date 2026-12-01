from collections import OrderedDict
from time import monotonic

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message


class AccessMiddleware(BaseMiddleware):
    def __init__(self, allowed_users: frozenset[int] | None):
        self.allowed_users = allowed_users
        self.windows: OrderedDict[int, tuple[float, int]] = OrderedDict()

    async def __call__(self, handler, event, data):
        if not isinstance(event, (Message, CallbackQuery)) or event.from_user is None:
            return await handler(event, data)
        user_id = event.from_user.id
        if self.allowed_users is not None and user_id not in self.allowed_users:
            await event.answer("Бот доступен участникам закрытого тестирования.")
            return None

        now = monotonic()
        while self.windows and now - next(iter(self.windows.values()))[0] >= 10:
            self.windows.popitem(last=False)
        started, count = self.windows.get(user_id, (now, 0))
        if count >= 8:
            if isinstance(event, CallbackQuery):
                await event.answer("Подождите несколько секунд и повторите запрос.")
            return None
        self.windows[user_id] = started, count + 1
        return await handler(event, data)


def allowed_users(value: str | None) -> frozenset[int] | None:
    if value is None:
        return None
    try:
        users = frozenset(int(item.strip()) for item in value.split(","))
    except ValueError as error:
        raise ValueError("Укажите Telegram ID участников в FINSCOPE_ALLOWED_USERS.") from error
    if any(user <= 0 for user in users):
        raise ValueError("Telegram ID участников должны быть положительными.")
    return users
