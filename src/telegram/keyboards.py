"""
Inline-клавиатуры для Telegram бота.
"""


from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Главное меню."""
    keyboard = [
        [InlineKeyboardButton("➕ Добавить алерт", callback_data="menu_add")],
        [InlineKeyboardButton("🔍 Скринер", callback_data="menu_screener")],
        [InlineKeyboardButton("💰 Текущие цены", callback_data="menu_prices")],
        [InlineKeyboardButton("📋 Мои алерты", callback_data="menu_list")],
        [InlineKeyboardButton("📊 Выгрузить данные", callback_data="menu_export")],
        [InlineKeyboardButton("ℹ️ Помощь", callback_data="menu_help")],
    ]
    return InlineKeyboardMarkup(keyboard)


def export_options_keyboard() -> InlineKeyboardMarkup:
    """Подменю выгрузки данных."""
    keyboard = [
        [InlineKeyboardButton("📋 Отслеживаемые алерты", callback_data="export_tracked")],
        [InlineKeyboardButton("✏️ Ввести тикеры вручную", callback_data="export_manual")],
        [InlineKeyboardButton("📜 История алертов", callback_data="history_menu")],
        [InlineKeyboardButton("🔙 Назад в меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def direction_keyboard() -> InlineKeyboardMarkup:
    """Выбор направления для алерта (шаг 3 пошагового диалога)."""
    keyboard = [
        [InlineKeyboardButton("🟢 Снизу вверх (long)", callback_data="dir_up")],
        [InlineKeyboardButton("🔴 Сверху вниз (short)", callback_data="dir_down")],
        [InlineKeyboardButton("⚪️ Любое пересечение", callback_data="dir_any")],
        [InlineKeyboardButton("🏠 Отмена", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def cancel_keyboard() -> InlineKeyboardMarkup:
    """Кнопка отмены (возврат в главное меню)."""
    keyboard = [[InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")]]
    return InlineKeyboardMarkup(keyboard)


def alerts_list_keyboard(
    rows: list[tuple],
    page: int = 0,
    pages: int = 1,
) -> InlineKeyboardMarkup:
    """
    Клавиатура для одной страницы списка алертов.

    rows: [(symbol, price, direction[, label])] — только алерты текущей страницы.
    `label` (Этап 10) — готовая подпись для кнопки: зона показывается
    диапазоном, точка — числом. Без четвёртого элемента подпись строится
    по `price`, поэтому старые вызовы работают как раньше.
    В самом начале — общая кнопка «Удалить все алерты» (с подтверждением).
    Для каждого символа на странице добавляется кнопка «удалить все»,
    плюс кнопки навигации ←/→ и возврат в меню.
    """
    keyboard: list[list[InlineKeyboardButton]] = [[
        InlineKeyboardButton(
            "🗑 Удалить все алерты",
            callback_data="alerts_clear_confirm",
        )
    ]]
    dir_emoji = {"up": "🟢", "down": "🔴", "any": "⚪️"}
    seen_symbols: set[str] = set()

    for row in rows:
        symbol, price, direction = row[0], row[1], row[2]
        label_price = row[3] if len(row) > 3 else f"{price:,.2f}"

        if symbol not in seen_symbols:
            seen_symbols.add(symbol)
            keyboard.append([
                InlineKeyboardButton(
                    f"🗑 Удалить все алерты {symbol}",
                    callback_data=f"del_all_{symbol}",
                )
            ])

        emoji = dir_emoji.get(direction, "❓")
        label = f"   {emoji} {symbol} @ {label_price}"
        callback = f"del|{symbol}|{price}|{direction}|{page}"
        keyboard.append([InlineKeyboardButton(label, callback_data=callback)])

    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                "← Назад", callback_data=f"list_page|{page - 1}",
            ))
        nav.append(InlineKeyboardButton(
            f"стр. {page + 1}/{pages}", callback_data=f"list_page|{page}",
        ))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(
                "Вперёд →", callback_data=f"list_page|{page + 1}",
            ))
        keyboard.append(nav)

    keyboard.append([
        InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")
    ])
    return InlineKeyboardMarkup(keyboard)


def alerts_clear_confirm_keyboard() -> InlineKeyboardMarkup:
    """Подтверждение удаления вообще всех активных алертов."""
    keyboard = [
        [InlineKeyboardButton(
            "🗑 Да, удалить все алерты",
            callback_data="alerts_clear_yes",
        )],
        [InlineKeyboardButton(
            "◀ Отмена",
            callback_data="menu_list",
        )],
    ]
    return InlineKeyboardMarkup(keyboard)


def screener_add_alert_keyboard(symbol: str) -> InlineKeyboardMarkup:
    """
    Кнопки под результатами скринера.
    Основное действие — добавить алерт на топ-1.
    """
    keyboard = [
        [InlineKeyboardButton(f"➕ Алерт на {symbol}", callback_data=f"scr_add_{symbol}")],
        [InlineKeyboardButton("🔄 Обновить", callback_data="scr_refresh")],
        [InlineKeyboardButton("📊 Выгрузить данные скринера", callback_data="export_screener")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def skip_note_keyboard() -> InlineKeyboardMarkup:
    """
    Клавиатура для шага ввода заметки: кнопка «пропустить».
    Используется в пошаговом диалоге добавления алерта.
    """
    keyboard = [
        [InlineKeyboardButton("⏭ Пропустить заметку", callback_data="skip_note")],
        [InlineKeyboardButton("🏠 Отмена", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)

# ==================== НАСТРОЙКИ ====================

def main_menu_keyboard_with_settings(threshold_describe: str) -> InlineKeyboardMarkup:
    """Главное меню с актуальным значением порога."""
    keyboard = [
        [InlineKeyboardButton("➕ Добавить алерт", callback_data="menu_add")],
        [InlineKeyboardButton("🔍 Скринер", callback_data="menu_screener")],
        [InlineKeyboardButton("📊 Сканер уровней", callback_data="ls_menu")],
        [InlineKeyboardButton("📈 Статистика разворотов", callback_data="rd_menu")],
        [InlineKeyboardButton("💼 Виртуальные сделки", callback_data="vt_menu")],
        [InlineKeyboardButton("💰 Текущие цены", callback_data="menu_prices")],
        [InlineKeyboardButton("📋 Мои алерты", callback_data="menu_list")],
        [InlineKeyboardButton("📊 Выгрузить данные", callback_data="menu_export")],
        [InlineKeyboardButton("📜 История алертов", callback_data="history_menu")],
        [InlineKeyboardButton(
            f"⚙️ Настройки (порог: {threshold_describe})",
            callback_data="settings_menu",
        )],
        [InlineKeyboardButton("ℹ️ Помощь", callback_data="menu_help")],
    ]
    return InlineKeyboardMarkup(keyboard)


def settings_menu_keyboard(
    threshold_describe: str,
    invalid_describe: str = "ВКЛ",
    depth_describe: str = "1000",
) -> InlineKeyboardMarkup:
    """Меню настроек."""
    keyboard = [
        [InlineKeyboardButton(
            f"⚙️ Порог алертов: {threshold_describe}",
            callback_data="settings_threshold",
        )],
        [InlineKeyboardButton(
            f"⛔ Hard-filter алерты: {invalid_describe}",
            callback_data="settings_toggle_invalid",
        )],
        [InlineKeyboardButton(
            f"📜 Глубина истории: {depth_describe}",
            callback_data="settings_history_depth",
        )],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)

def toggle_invalid_alerts_keyboard(current_enabled: bool) -> InlineKeyboardMarkup:
    """
    Экран подтверждения переключения флага hard-filter-алертов.

    current_enabled — текущее состояние (True/False).
    """
    if current_enabled:
        # Сейчас ВКЛ — предлагаем ВЫКЛЮЧИТЬ
        action_label = "⛔ Выключить (не слать hard-filter)"
        next_value = "0"
    else:
        # Сейчас ВЫКЛ — предлагаем ВКЛЮЧИТЬ
        action_label = "✅ Включить (слать hard-filter)"
        next_value = "1"

    keyboard = [
        [InlineKeyboardButton(
            action_label,
            callback_data=f"set_invalid|{next_value}",
        )],
        [InlineKeyboardButton("◀ Назад", callback_data="settings_menu")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)

def threshold_presets_keyboard(
    presets: tuple[float, ...],
    current: float,
) -> InlineKeyboardMarkup:
    """
    Выбор порога из пресетов.

    presets — кортеж порогов из Config.ALERT_SCORE_PRESETS.
    current — текущий порог, чтобы отметить активный ✅.
    """
    keyboard: list[list[InlineKeyboardButton]] = []

    # Пресеты в один ряд (или два, если их много)
    row: list[InlineKeyboardButton] = []
    for p in presets:
        label = "ВСЕ" if p == float("-inf") else f"≥ {p:g}"
        if abs(p - current) < 1e-9:
            label = f"✅ {label}"
        # callback_data: set_score|<value>  (значение передаём строкой)
        cb = f"set_score|{p}"
        row.append(InlineKeyboardButton(label, callback_data=cb))

    # Разбиваем по 2 в ряд, чтобы не было слишком широко
    for i in range(0, len(row), 2):
        keyboard.append(row[i:i + 2])

    keyboard.append([
        InlineKeyboardButton("✏️ Свой порог", callback_data="set_score_custom")
    ])
    keyboard.append([
        InlineKeyboardButton("◀ Назад", callback_data="settings_menu")
    ])
    return InlineKeyboardMarkup(keyboard)


def settings_custom_score_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура при вводе своего порога вручную."""
    keyboard = [
        [InlineKeyboardButton("◀ Назад", callback_data="settings_threshold")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)

# ==================== ГЛУБИНА ИСТОРИИ ====================

def history_depth_keyboard(
    presets: tuple[int, ...],
    current: int,
) -> InlineKeyboardMarkup:
    """
    Выбор глубины истории алертов.

    presets — кортеж из Config.HISTORY_DEPTH_PRESETS.
    current — текущая глубина, чтобы отметить активный ✅.
    """
    keyboard: list[list[InlineKeyboardButton]] = []

    row: list[InlineKeyboardButton] = []
    for p in presets:
        label = f"{p}"
        if p == current:
            label = f"✅ {p}"
        row.append(InlineKeyboardButton(label, callback_data=f"set_depth|{p}"))

    # Разбиваем по 2 в ряд
    for i in range(0, len(row), 2):
        keyboard.append(row[i:i + 2])

    keyboard.append([
        InlineKeyboardButton("✏️ Свой", callback_data="set_depth_custom")
    ])
    keyboard.append([
        InlineKeyboardButton("◀ Назад", callback_data="settings_menu")
    ])
    return InlineKeyboardMarkup(keyboard)


def history_custom_depth_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура при вводе своего значения глубины."""
    keyboard = [
        [InlineKeyboardButton("◀ Назад", callback_data="settings_history_depth")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def alert_history_menu_keyboard(count: int) -> InlineKeyboardMarkup:
    """Меню «История алертов» (из главного меню)."""
    keyboard = [
        [InlineKeyboardButton(
            f"📄 Выгрузить CSV ({count} записей)",
            callback_data="history_export_csv",
        )],
        [InlineKeyboardButton(
            "🗑 Очистить историю",
            callback_data="history_clear_confirm",
        )],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def alert_history_clear_confirm_keyboard() -> InlineKeyboardMarkup:
    """Подтверждение очистки истории."""
    keyboard = [
        [InlineKeyboardButton(
            "🗑 Да, очистить всё",
            callback_data="history_clear_yes",
        )],
        [InlineKeyboardButton(
            "◀ Отмена",
            callback_data="history_menu",
        )],
    ]
    return InlineKeyboardMarkup(keyboard)

# ==================== СКАНЕР УРОВНЕЙ (Этап 6) ====================

def level_scan_menu_keyboard(
    enabled: bool,
    hours_utc: str,
    min_score: float,
) -> InlineKeyboardMarkup:
    """Меню сканера уровней (открывается из главного меню)."""
    status = "ВКЛ" if enabled else "ВЫКЛ"
    keyboard = [
        [InlineKeyboardButton(
            "▶️ Запустить сейчас",
            callback_data="ls_scan_now",
        )],
        [InlineKeyboardButton(
            f"🔔 Автоскан: {status} ({hours_utc} UTC)",
            callback_data="ls_toggle_enabled",
        )],
        [InlineKeyboardButton(
            f"🎯 Порог score: ≥ {min_score:g}",
            callback_data="ls_set_min_score",
        )],
        [InlineKeyboardButton(
            f"⏰ Часы UTC: {hours_utc}",
            callback_data="ls_set_hours",
        )],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def level_scan_hours_presets_keyboard(
    presets: tuple[str, ...],
    current: str,
) -> InlineKeyboardMarkup:
    """Пресеты часов UTC для сканера."""
    keyboard: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for p in presets:
        label = p
        if p == current:
            label = f"✅ {p}"
        row.append(InlineKeyboardButton(
            label, callback_data=f"ls_set_hours|{p}",
        ))
    for i in range(0, len(row), 2):
        keyboard.append(row[i:i + 2])
    keyboard.append([
        InlineKeyboardButton("✏️ Свои часы", callback_data="ls_set_hours_custom"),
    ])
    keyboard.append([
        InlineKeyboardButton("◀ Назад", callback_data="ls_menu"),
    ])
    return InlineKeyboardMarkup(keyboard)


def level_scan_score_presets_keyboard(
    presets: tuple[float, ...],
    current: float,
) -> InlineKeyboardMarkup:
    """Пресеты порога score для сканера."""
    keyboard: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for p in presets:
        label = f"≥ {p:g}"
        if abs(p - current) < 1e-9:
            label = f"✅ {label}"
        row.append(InlineKeyboardButton(
            label, callback_data=f"ls_set_min_score|{p}",
        ))
    for i in range(0, len(row), 2):
        keyboard.append(row[i:i + 2])
    keyboard.append([
        InlineKeyboardButton("◀ Назад", callback_data="ls_menu"),
    ])
    return InlineKeyboardMarkup(keyboard)

# ==================== ДНЕВНИК РАЗВОРОТОВ (Этап 7) ====================

def rd_menu_keyboard(
    enabled: bool,
    min_n_display: int,
    total: int,
) -> InlineKeyboardMarkup:
    """Меню дневника разворотов."""
    status = "ВКЛ" if enabled else "ВЫКЛ"

    keyboard: list[list[InlineKeyboardButton]] = []

    if total > 0:
        keyboard.append([
            InlineKeyboardButton(
                "📊 Показать статистику",
                callback_data="rd_show_stats",
            ),
        ])

    keyboard.append([
        InlineKeyboardButton(
            f"🔔 Запись: {status}",
            callback_data="rd_toggle_enabled",
        ),
    ])
    keyboard.append([
        InlineKeyboardButton(
            f"🎯 Мин. n для показа: {min_n_display}",
            callback_data="rd_set_min_n",
        ),
    ])
    if total > 0:
        keyboard.append([
            InlineKeyboardButton(
                "📄 Выгрузить CSV",
                callback_data="rd_export_csv",
            ),
        ])
        keyboard.append([
            InlineKeyboardButton(
                "🗑 Очистить дневник",
                callback_data="rd_clear_confirm",
            ),
        ])
    keyboard.append([
        InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(keyboard)


def rd_min_n_presets_keyboard(
    presets: tuple[int, ...],
    current: int,
) -> InlineKeyboardMarkup:
    """Пресеты порога min_n для показа статистики."""
    keyboard: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for p in presets:
        label = str(p)
        if p == current:
            label = f"✅ {p}"
        row.append(InlineKeyboardButton(
            label, callback_data=f"rd_set_min_n|{p}",
        ))
    for i in range(0, len(row), 2):
        keyboard.append(row[i:i + 2])
    keyboard.append([
        InlineKeyboardButton("✏️ Свой", callback_data="rd_set_min_n_custom"),
    ])
    keyboard.append([
        InlineKeyboardButton("◀ Назад", callback_data="rd_menu"),
    ])
    return InlineKeyboardMarkup(keyboard)


def rd_clear_confirm_keyboard() -> InlineKeyboardMarkup:
    """Подтверждение очистки дневника."""
    keyboard = [
        [InlineKeyboardButton(
            "🗑 Да, очистить всё",
            callback_data="rd_clear_yes",
        )],
        [InlineKeyboardButton(
            "◀ Отмена",
            callback_data="rd_menu",
        )],
    ]
    return InlineKeyboardMarkup(keyboard)

# ==================== ВИРТУАЛЬНЫЕ СДЕЛКИ ====================

def vt_menu_keyboard(enabled: bool, total: int, active: int) -> InlineKeyboardMarkup:
    """Меню виртуального трейдера."""
    status = "ВКЛ" if enabled else "ВЫКЛ"

    keyboard = []
    if active > 0:
        keyboard.append([
            InlineKeyboardButton("🟢 Активные сделки", callback_data="vt_list_active")
        ])
    if total > 0:
        keyboard.append([
            InlineKeyboardButton("📜 История сделок", callback_data="vt_list_closed")
        ])
        keyboard.append([
            InlineKeyboardButton("📊 Статистика", callback_data="vt_stats")
        ])
        keyboard.append([
            InlineKeyboardButton("📄 Экспорт CSV", callback_data="vt_export")
        ])

    keyboard.append([
        InlineKeyboardButton(f"🔔 Запись: {status}", callback_data="vt_toggle_enabled")
    ])
    keyboard.append([
        InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")
    ])
    return InlineKeyboardMarkup(keyboard)


def vt_list_keyboard(status_filter: str) -> InlineKeyboardMarkup:
    """Клавиатура под списком сделок."""
    keyboard = [
        [InlineKeyboardButton("◀ Назад в меню", callback_data="vt_menu")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def vt_trade_card_keyboard(trade_id: str) -> InlineKeyboardMarkup:
    """Клавиатура под карточкой сделки."""
    keyboard = [
        [InlineKeyboardButton("🗑 Отменить сделку", callback_data=f"vt_cancel|{trade_id}")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="menu_main")],
    ]
    return InlineKeyboardMarkup(keyboard)