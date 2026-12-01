from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from app.miniapp_config import miniapp_url


def main_keyboard(market_enabled: bool = False, *, include_miniapp: bool = True):
    cabinet = [
        [InlineKeyboardButton(text="Добавить сделку", callback_data="new_trade"),
         InlineKeyboardButton(text="Добавить выплату", callback_data="new_payment")],
        [InlineKeyboardButton(text="Создать цель", callback_data="new_goal"),
         InlineKeyboardButton(text="Начальный остаток", callback_data="new_opening")],
        [InlineKeyboardButton(text="План выплаты", callback_data="new_event"),
         InlineKeyboardButton(text="Рассчитать облигацию", callback_data="new_calculator")],
        [InlineKeyboardButton(text="Дашборд", callback_data="menu_dashboard"),
         InlineKeyboardButton(text="Аналитика", callback_data="menu_analytics")],
        [InlineKeyboardButton(text="Мой портфель", callback_data="menu_portfolio"),
         InlineKeyboardButton(text="Ручная оценка", callback_data="menu_manual_price")],
        [InlineKeyboardButton(text="Импорт CSV / XLSX", callback_data="menu_import"),
         InlineKeyboardButton(text="Календарь", callback_data="menu_calendar")],
        [InlineKeyboardButton(text="Калькулятор облигаций", callback_data="menu_bond_calc"),
         InlineKeyboardButton(text="Мои цели", callback_data="menu_goals")],
        [InlineKeyboardButton(text="Управлять целями", callback_data="manage_goal_list_0"),
         InlineKeyboardButton(text="Личные данные", callback_data="menu_privacy")],
    ]
    url = miniapp_url() if include_miniapp else None
    if url:
        cabinet.insert(0, [InlineKeyboardButton(text="Открыть FinScope", web_app=WebAppInfo(url=url))])
    if not market_enabled:
        return InlineKeyboardMarkup(inline_keyboard=cabinet)
    return InlineKeyboardMarkup(inline_keyboard=[
        *cabinet,
        [
            InlineKeyboardButton(
                text="📈 Акции",
                callback_data="menu_stocks"
            ),
            InlineKeyboardButton(
                text="📊 Облигации",
                callback_data="menu_bonds"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔔 Уведомления",
                callback_data="menu_alerts"
            )
        ]
    ])


def stocks_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Найти акцию", callback_data="search_stock")],
        [
            InlineKeyboardButton(
                text="Сбербанк",
                callback_data="stock_SBER"
            )
        ],
        [
            InlineKeyboardButton(
                text="Газпром",
                callback_data="stock_GAZP"
            )
        ],
        [
            InlineKeyboardButton(
                text="Лукойл",
                callback_data="stock_LKOH"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Главное меню",
                callback_data="menu_home"
            )
        ]
    ])


def home_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_home")
    ]])


def portfolio_keyboard(market_enabled: bool = False):
    keyboard = home_keyboard()
    keyboard.inline_keyboard.insert(0, [
        InlineKeyboardButton(text="Исправить сделку", callback_data="manage_trade_list_0"),
        InlineKeyboardButton(text="Исправить выплату", callback_data="manage_payment_list_0"),
    ])
    keyboard.inline_keyboard.insert(0, [
        InlineKeyboardButton(text="Журнал сделок", callback_data="trade_history"),
    ])
    keyboard.inline_keyboard.insert(1, [
        InlineKeyboardButton(text="Прибыль и убыток", callback_data="portfolio_profit")
    ])
    keyboard.inline_keyboard.insert(0, [
        InlineKeyboardButton(text="Добавить сделку", callback_data="new_trade"),
        InlineKeyboardButton(text="Добавить выплату", callback_data="new_payment"),
    ])
    if market_enabled:
        keyboard.inline_keyboard[0].insert(0, InlineKeyboardButton(
            text="Оценить портфель", callback_data="portfolio_value"
        ))
    return keyboard


def search_results_keyboard(matches):
    buttons = [
        [InlineKeyboardButton(text=f"{ticker} · {name}", callback_data=f"stock_{ticker}")]
        for ticker, name in matches
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Акции", callback_data="menu_stocks")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)
