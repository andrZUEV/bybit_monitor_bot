"""
Модуль мониторинга цен и объёмов.

Версия 3.0 (WebSocket):
- Основной режим — WS-push (BybitWebSocketClient). Подписки обновляются
  раз в Config.WS_SYMBOL_REFRESH секунд по alerts.json.
- Fallback — REST-поллинг (старый _poll_once). Включается, если
  Config.USE_WEBSOCKET=False или WS-клиент не передан.
- Klines по-прежнему через REST, только при срабатывании алерта.
- Прогрев prev_price: первый тик по символу только запоминает цену,
  кросс не проверяется (то же поведение, что и в REST-версии).
- Кэш _assets_by_symbol для быстрого поиска Asset по тикеру из WS.
- states[symbol] НЕ удаляются при исчезновении символа из alerts.json:
  это защищает от гонки с WS-потоком и сохраняет prev_price между
  удалением/повторным добавлением того же уровня.

Версия 2.0 (REST):
- Лимиты klines увеличены до 250 (для корректного count_touches за 48ч)
- Интервалы/периоды берутся из Config, если не переданы явно
- Прогрев состояния при старте: первый тик только запоминает prev_price
- CooldownManager получает путь из Config
"""

import logging
import os
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# Добавляем корень проекта в путь (для запуска python main.py)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.api.bybit_client import BybitClient, TickerData
from src.core.alert_history import AlertHistory, build_alert_record
from src.core.alerts import AlertsManager, Asset
from src.core.analyzer import evaluate_alert, format_alert_message
from src.core.cooldown import CooldownManager
from src.core.reversal_diary import (
    ReversalDiary,
    ReversalResolution,
    build_record_key,
    build_setup_key,
    humanize_setup_key,
)
from src.core.risk import RiskConfig, risk_config_from_env
from src.core.settings import RuntimeSettings
from src.core.vt_pending import register_vt_take
from src.utils.config import Config
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)


# ==================== КОНСТАНТЫ ====================

# Лимиты свечей для анализа.
# 15m: 300 свечей = ~75ч (хватает для count_touches за 48ч)
# 1H:  300 свечей = ~12.5д (для ATR-1h, runway)
# 4H:  400 свечей = ~66 дней (для EMA50 + наклон + уровни)
# 1D:  200 свечей = ~200 дней (для зеркальных уровней, HH/HL)
KLINES_15M_LIMIT = Config.EXPORT_LIMITS["15"]   # 300
KLINES_1H_LIMIT = Config.EXPORT_LIMITS["60"]    # 300
KLINES_4H_LIMIT = Config.EXPORT_LIMITS["240"]   # 400
KLINES_1D_LIMIT = Config.EXPORT_LIMITS["D"]     # 200

# TTL кэша klines (в секундах). 1H меняется раз в час, 1D — раз в сутки.
KLINES_1H_TTL = 3600
KLINES_1D_TTL = 86400

# Короткий кулдаун после неудачной отправки в Telegram (секунды).
# Даёт повторную попытку, но не долбит API на каждом тике.
TELEGRAM_FAILURE_COOLDOWN = 60


# ==================== DTO ====================

class CrossDirection(Enum):
    UP = "up"
    DOWN = "down"


@dataclass
class AlertEvent:
    event_type: str
    symbol: str
    category: str
    current_price: float
    message: str
    extra: dict[str, Any] = field(default_factory=dict)
    reply_markup: Any = None


@dataclass
class AssetState:
    prev_price: float | None = None
    prev_volume: float | None = None
    last_volume_alert_time: float = 0
    triggered_alerts: dict[str, bool] = field(default_factory=dict)


# ==================== МОНИТОР ====================

class Monitor:
    def __init__(
        self,
        alerts_manager: AlertsManager,
        on_alert_callback: Callable[[AlertEvent], bool],
        bybit_client: BybitClient | None = None,
        # REST-fallback:
        poll_interval: float = 4.0,
        # legacy, не используется:
        volume_threshold: float = 5.0,
        volume_cooldown: float = 300.0,
        # общие:
        price_reset_threshold: float = 0.005,
        candle_interval: str = "15",
        candle_periods: int = 20,
        candle_volume_multiplier: float = 3.0,
        alert_cooldown_minutes: int = 25,
        # WS:
        ws_client: Any | None = None,   # BybitWebSocketClient (ленивый импорт)
        use_websocket: bool = True,
        settings: RuntimeSettings | None = None,
        alert_history: AlertHistory | None = None,
        reversal_diary: ReversalDiary | None = None,
        # True — обрабатывать алерты прямо в колбэке (тесты, отладка).
        # False — складывать в очередь и обрабатывать в отдельном потоке,
        # чтобы REST/Telegram не блокировали WS-поток.
        process_inline: bool = True,
    ):
        self.alerts_manager = alerts_manager
        self.on_alert = on_alert_callback
        self.settings = settings or RuntimeSettings()
        self.alert_history = alert_history or AlertHistory(
            path=Config.ALERT_HISTORY_FILE,
            max_records=self.settings.alert_history_depth,
        )
        # Дневник разворотов (Этап 7). Если не передан — создаём из Config.
        # Может быть None, если фича выключена.
        self.reversal_diary: ReversalDiary | None = None
        if Config.REVERSAL_DIARY_ENABLED:
            from src.core.reversal_diary import get_reversal_diary
            self.reversal_diary = get_reversal_diary()
        self.poll_interval = poll_interval
        self.volume_threshold = volume_threshold  # legacy, не используется
        self.volume_cooldown = volume_cooldown    # legacy, не используется
        self.price_reset_threshold = price_reset_threshold
        self.candle_interval = candle_interval
        self.candle_periods = candle_periods
        self.candle_volume_multiplier = candle_volume_multiplier

        # REST-клиент нужен для:
        #   - fallback-поллинга,
        #   - получения klines/volume при срабатывании алерта.
        self.client = bybit_client or BybitClient()

        # Путь к cooldowns.json — из Config
        self.cooldown_manager = CooldownManager(
            cooldown_minutes=alert_cooldown_minutes,
            storage_path=str(Config.COOLDOWNS_FILE),
        )

        self.states: dict[str, AssetState] = {}
        # Кэш klines для 1H/1D (не дёргаем Bybit на каждый алерт)
        # (symbol, category) -> (timestamp, klines)
        self._klines_1h_cache: dict[tuple[str, str], tuple[float, list[list]]] = {}
        self._klines_1d_cache: dict[tuple[str, str], tuple[float, list[list]]] = {}
        self._klines_cache_lock = threading.Lock()

        # Risk-конфиг (Этап 4). Строится один раз. Если EQUITY=0 — None,
        # тогда evaluate_alert не считает план сделки.
        self.risk_cfg: RiskConfig | None = None
        if Config.EQUITY > 0:
            self.risk_cfg = risk_config_from_env(
                equity=Config.EQUITY,
                risk_pct=Config.RISK_PCT,
                lot_step=Config.LOT_STEP,
                min_qty=Config.MIN_QTY,
                max_qty=Config.MAX_QTY,
                atr_multiplier=Config.ATR_MULTIPLIER,
            )
            logger.info(
                f"💰 Risk-модуль включён: equity={Config.EQUITY}, "
                f"risk_pct={Config.RISK_PCT * 100:.2f}%"
            )
        else:
            logger.warning(
                "⚠️ EQUITY=0 в .env → risk-модуль выключен, "
                "алерты без плана сделки"
            )
        # Кэш: symbol -> Asset. Обновляется в _refresh_subscriptions().
        self._assets_by_symbol: dict[str, Asset] = {}
        self._cache_lock = threading.Lock()

        # Управление жизненным циклом
        self._running = False
        self._stop_event = threading.Event()
        self._refresh_thread: threading.Thread | None = None

        # Обработка алертов вне WS-потока (REST klines + Telegram send).
        self.process_inline = process_inline
        self._alert_queue: queue.Queue[str | None] = queue.Queue()
        self._pending_alerts: dict[str, tuple] = {}
        self._pending_lock = threading.Lock()
        self._worker_stop = threading.Event()
        self._worker_thread: threading.Thread | None = None

        # REST-polling счётчик (для fallback)
        self._poll_count = 0

        # WebSocket
        self.use_websocket = use_websocket
        self._ws_client = ws_client  # может быть None — создадим ниже
        if self.use_websocket and self._ws_client is None:
            # Ленивый импорт, чтобы не тянуть websocket-client, если WS выключен
            from src.api.bybit_ws import BybitWebSocketClient

            self._ws_client = BybitWebSocketClient(
                url=Config.WS_URL,
                on_ticker=self._on_ticker_update,
                ping_interval=Config.WS_PING_INTERVAL,
                reconnect_delay=Config.WS_RECONNECT_DELAY,
            )

    # ==================== ПРОВЕРКА ЦЕН ====================

    @staticmethod
    def _distance_to_zone(price: float, low: float, high: float) -> float:
        """Расстояние от цены до зоны (0, если цена внутри)."""
        if low <= price <= high:
            return 0.0
        if price < low:
            return low - price
        return price - high

    def _check_price_cross(
        self,
        asset: Asset,
        ticker: TickerData,
        state: AssetState,
        prev_price: float | None = None,
    ) -> None:
        """Проверяет пересечения цены с уровнями алертов.

        prev_price передаётся из WS-потока (снимок на момент тика), чтобы
        обработка в отдельном потоке не зависела от уже обновлённого
        state.prev_price.
        """
        prev = state.prev_price if prev_price is None else prev_price
        if prev is None:
            return

        curr = ticker.price

        for rule in asset.alerts:
            direction = rule.direction
            # Центр/точка: стабильный ключ кулдауна, истории и callback'ов.
            target = float(rule.price)
            # Этап 10: вход в зону определяется её границей, а не центром.
            # Для точечного алерта low == high == price, поэтому логика
            # остаётся прежней.
            low, high = rule.low, rule.high
            alert_key = f"{target}_{direction}"

            crossed_up = prev < low and curr >= low
            crossed_down = prev > high and curr <= high

            if not (crossed_up or crossed_down):
                # Сброс флага, если цена отошла от уровня/зоны
                if direction == "up" and curr < low or direction == "down" and curr > high:
                    state.triggered_alerts[alert_key] = False
                elif direction == "any":
                    distance = self._distance_to_zone(curr, low, high) / target if target > 0 else 0
                    if distance > self.price_reset_threshold:
                        state.triggered_alerts[alert_key] = False
                continue

            cross_type = CrossDirection.UP if crossed_up else CrossDirection.DOWN
            should_alert = (direction == "any") or (direction == cross_type.value)
            is_triggered = state.triggered_alerts.get(alert_key, False)

            if should_alert and not is_triggered:
                # 1. Кулдаун ДО запросов свечей (защита от спама API)
                if not self.cooldown_manager.can_send(asset.symbol, target, direction):
                    logger.debug(
                        f"⏭️ Алерт ПРОПУЩЕН (кулдаун): {asset.symbol} @ {target}"
                    )
                    # После сбоя отправки действует короткий кулдаун:
                    # флаг не поднимаем, иначе повторная попытка не случится.
                    if not self.cooldown_manager.short_cooldown_active(
                        asset.symbol, target, direction
                    ):
                        state.triggered_alerts[alert_key] = True
                    continue

                # 2. Получаем свечи и объём ТОЛЬКО если не в кулдауне
                klines_15m = self.client.get_klines(
                    asset.symbol, asset.category, "15", KLINES_15M_LIMIT
                )
                klines_4h = self.client.get_klines(
                    asset.symbol, asset.category, "240", KLINES_4H_LIMIT
                )
                klines_1h = self._get_klines_cached(
                    asset.symbol, asset.category, "60",
                    KLINES_1H_LIMIT, KLINES_1H_TTL,
                )
                klines_1d = self._get_klines_cached(
                    asset.symbol, asset.category, "D",
                    KLINES_1D_LIMIT, KLINES_1D_TTL,
                )

                if klines_15m and klines_4h:
                    evaluation = evaluate_alert(
                        symbol=asset.symbol,
                        level=target,
                        direction=direction,
                        current_price=curr,
                        alert_created_at=rule.created_at,
                        klines_15m=klines_15m,
                        klines_4h=klines_4h,
                        klines_1h=klines_1h,
                        klines_1d=klines_1d,
                        risk_cfg=self.risk_cfg,
                    )

                    # Этап 9: объёмное отношение считает сам analyzer из тех же
                    # klines_15m — отдельный REST-запрос больше не нужен.
                    volume_ratio = float(evaluation.get("vol_ratio") or 0.0)

                    hard_filter = evaluation.get("hard_filter")
                    score_val = evaluation["score"]
                    verdict = evaluation["verdict"]

                    # «Стратегически идеальный» сетап — как если бы алерт ушёл в Telegram.
                    # Нужен для оффлайн-анализа: понять, правильно ли фильтры отсортировали.
                    meets_verdict = verdict != "❌ None"
                    meets_hard_filter = (hard_filter is None or self.settings.send_invalid_alerts)
                    meets_score = score_val >= self.settings.alert_min_score

                    strategy_pass = meets_verdict and meets_hard_filter and meets_score

                    # Определяем, отправлять ли в Telegram
                    should_send = strategy_pass  # пока упрощённо: если стратегия пройдена — шлём
                    skip_reason: str | None = None
                    if should_send:
                        skip_reason = None
                    elif not meets_verdict:
                        skip_reason = "verdict_none"
                    elif not meets_score:
                        skip_reason = "score_below"
                    elif not meets_hard_filter:
                        skip_reason = "hard_filter_disabled"
                    else:
                        skip_reason = "unknown"

                    # Пропускаем отправку, если гейты не пропустили.
                    # Такие алерты всё равно пишем в историю — для анализа.
                    if not should_send:
                        self._record_alert(
                            evaluation=evaluation,
                            symbol=asset.symbol,
                            level=target,
                            direction=direction,
                            current_price=curr,
                            volume_ratio=volume_ratio,
                            was_sent=False,
                            skip_reason=skip_reason,
                            strategy_pass=strategy_pass,
                        )
                        logger.info(
                            f"⏭️ Алерт НЕ ОТПРАВЛЕН ({skip_reason}): "
                            f"{asset.symbol} @ {target} "
                            f"(score={score_val}, hard_filter={hard_filter}, "
                            f"verdict={verdict})"
                        )
                        state.triggered_alerts[alert_key] = True
                        continue
                    # --- Отправка ---
                    probability_line = self._build_probability_line(
                        evaluation, asset.symbol, direction,
                    )
                    message = format_alert_message(
                        symbol=asset.symbol,
                        level=target,
                        direction=direction,
                        current_price=curr,
                        evaluation=evaluation,
                        setup_note=rule.setup_note,
                        probability_line=probability_line,
                        level_label=rule.zone_label(",.4f" if rule.is_zone else ",.2f"),
                        alert_created_at=rule.created_at,
                        scenario=rule.scenario,
                    )

                    buttons = []
                    
                    # Кнопка "Взять в дневник" (только если есть реальный план)
                    risk = evaluation.get("risk")
                    if (
                        risk is not None
                        and risk.stop > 0
                        and risk.tp1 > 0
                    ):
                        # В callback — только короткий id: цены с плавающей
                        # точкой не влезают в лимит Telegram (64 байта).
                        vt_key = register_vt_take(
                            symbol=asset.symbol,
                            entry=risk.entry,
                            stop=risk.stop,
                            tp1=risk.tp1,
                            tp2=risk.tp2,
                            direction=direction,
                        )
                        cb_data = f"vt_take|{vt_key}"
                        
                        # Если риск не valid — предупредим (через текст)
                        label = "📝 Взять в дневник"
                        if not risk.valid:
                            label = "⚠️ Взять в дневник (риск)"
                            
                        buttons.append([
                            InlineKeyboardButton(label, callback_data=cb_data)
                        ])

                    buttons.extend([
                        [InlineKeyboardButton(
                            f"🗑 Удалить {asset.symbol} @ {target}",
                            callback_data=f"del|{asset.symbol}|{target}|{direction}",
                        )],
                        [InlineKeyboardButton(
                            f"📊 Выгрузить данные {asset.symbol}",
                            callback_data=f"export_alert_{asset.symbol}",
                        )],
                        [InlineKeyboardButton(
                            "🏠 Главное меню", callback_data="menu_main"
                        )],
                    ])
                    
                    alert_keyboard = InlineKeyboardMarkup(buttons)

                    event = AlertEvent(
                        event_type="price_cross",
                        symbol=asset.symbol,
                        category=asset.category,
                        current_price=curr,
                        message=message,
                        extra={
                            "target": target,
                            "direction": direction,
                            "volume_ratio": volume_ratio,
                            "evaluation": evaluation,
                        },
                        reply_markup=alert_keyboard,
                    )

                    sent = False
                    try:
                        sent = bool(self.on_alert(event))
                    except Exception as e:
                        logger.error(
                            f"Ошибка отправки алерта {asset.symbol}@{target}: {e}",
                            exc_info=True,
                        )

                    if sent:
                        self.cooldown_manager.mark_sent(
                            asset.symbol, target, direction
                        )
                        state.triggered_alerts[alert_key] = True
                        skip_reason = None
                        # Дневник разворотов — только по доставленным алертам.
                        self._maybe_create_diary_pending(
                            evaluation=evaluation,
                            symbol=asset.symbol,
                            level=target,
                            direction=direction,
                            candle_ts=evaluation.get("candle_ts", 0),
                            hard_filter=hard_filter,
                        )
                        logger.info(
                            f"🔔 Алерт ОТПРАВЛЕН: {asset.symbol} @ {target} "
                            f"(Score: {evaluation['score']}"
                            + (f", hard_filter={hard_filter}" if hard_filter else "")
                            + ")"
                        )
                    else:
                        # Пользователь алерт не получил — обычный кулдаун не
                        # ставим. Короткий кулдаун защищает API от долбёжки,
                        # после него будет новая попытка.
                        self.cooldown_manager.mark_sent(
                            asset.symbol, target, direction,
                            seconds=TELEGRAM_FAILURE_COOLDOWN,
                        )
                        skip_reason = "telegram_error"
                        logger.error(
                            f"❌ Алерт не доставлен: {asset.symbol} @ {target}; "
                            f"повтор через {TELEGRAM_FAILURE_COOLDOWN}s"
                        )

                    self._record_alert(
                        evaluation=evaluation,
                        symbol=asset.symbol,
                        level=target,
                        direction=direction,
                        current_price=curr,
                        volume_ratio=volume_ratio,
                        was_sent=sent,
                        skip_reason=skip_reason,
                        strategy_pass=strategy_pass,
                    )
                else:
                    logger.warning(
                        f"⚠️ Не удалось получить данные для анализа: {asset.symbol}"
                    )
                    # Флаг ставим, чтобы не дёргать API на каждом тике.
                    state.triggered_alerts[alert_key] = True

    # ==================== REVERSAL DIARY ====================

    def _record_alert(
        self,
        *,
        evaluation: dict,
        symbol: str,
        level: float,
        direction: str,
        current_price: float,
        volume_ratio: float,
        was_sent: bool,
        skip_reason: str | None,
        strategy_pass: bool,
    ) -> None:
        """Пишет AlertRecord в историю. Ошибки записи не роняют мониторинг."""
        try:
            record = build_alert_record(
                evaluation=evaluation,
                symbol=symbol,
                level=level,
                direction=direction,
                current_price=current_price,
                alert_age_hours=evaluation.get("age_hours", 0.0),
                volume_ratio=volume_ratio,
                was_sent=was_sent,
                skip_reason=skip_reason,
                strategy_pass=strategy_pass,
            )
            self.alert_history.append(record)
        except Exception as e:
            logger.error(
                f"⚠️ Не удалось записать AlertRecord: {e}",
                exc_info=True,
            )

    def _maybe_create_diary_pending(
        self,
        *,
        evaluation: dict,
        symbol: str,
        level: float,
        direction: str,
        candle_ts: int,
        hard_filter: str | None,
    ) -> None:
        """
        Создаёт pending-запись в дневнике разворотов.

        Условия «не писать»:
          - дневник выключен / отсутствует,
          - direction == 'any' (нет направления — нет разворота),
          - hard_filter is not None и REVERSAL_RECORD_WEAK=False,
          - candle_ts == 0 (нет данных о свече),
          - atr_value is None или <= 0 (нечем мерить движение).
        """
        if self.reversal_diary is None:
            return

        if direction not in ("up", "down"):
            return

        if hard_filter is not None and not Config.REVERSAL_RECORD_WEAK:
            return

        if candle_ts <= 0:
            return

        atr_1h = evaluation.get("atr_value")
        if atr_1h is None or atr_1h <= 0:
            return

        # Собираем сетап-ключ из полей evaluation.
        setup_key = build_setup_key(
            pattern=evaluation.get("pattern"),
            volume_ratio=float(evaluation.get("vol_ratio", 0.0)),
            wick_beyond=bool(evaluation.get("wick_beyond_level", False)),
            htf_trend=str(evaluation.get("htf_trend", "side")),
            htf_against=bool(evaluation.get("htf_against", False)),
            rsi=(
                float(evaluation["rsi"])
                if evaluation.get("rsi") is not None else None
            ),
            direction=direction,
        )

        record_key = build_record_key(symbol, level, direction, candle_ts)
        res = ReversalResolution(
            record_key=record_key,
            symbol=symbol,
            direction=direction,
            setup_key=setup_key,
            status="pending",
            created_at=time.time(),
        )

        try:
            self.reversal_diary.create_pending(res)
            logger.debug(
                f"📔 Diary pending: {record_key} | {setup_key}"
            )
        except Exception as e:
            logger.error(
                f"📔 Не удалось записать diary pending: {e}",
                exc_info=True,
            )

    def _build_probability_line(
        self,
        evaluation: dict,
        symbol: str,
        direction: str,
    ) -> str | None:
        """
        Строит строку "📈 История: <setup> → X% (n=N)" или None.

        Возвращает None, если:
          - дневник выключен / отсутствует,
          - direction == 'any' (нет направления),
          - setup-ключ не собрать,
          - по сетапу n < reversal_min_n_display.
        """
        if self.reversal_diary is None:
            return None
        if not self.settings.reversal_diary_enabled:
            return None
        if direction not in ("up", "down"):
            return None

        setup_key = build_setup_key(
            pattern=evaluation.get("pattern"),
            volume_ratio=float(evaluation.get("vol_ratio", 0.0)),
            wick_beyond=bool(evaluation.get("wick_beyond_level", False)),
            htf_trend=str(evaluation.get("htf_trend", "side")),
            htf_against=bool(evaluation.get("htf_against", False)),
            rsi=(
                float(evaluation["rsi"])
                if evaluation.get("rsi") is not None else None
            ),
            direction=direction,
        )

        result = self.reversal_diary.probability_for(
            symbol=symbol,
            setup_key=setup_key,
            min_n=self.settings.reversal_min_n_display,
        )
        if result is None:
            return None

        rate, n = result
        human = humanize_setup_key(setup_key)
        # Экранируем — на случай экзотических символов.
        return f"📈 История: {human} → {rate:.0%} (n={n})"

    # ==================== КЭШ KLINES 1H/1D ====================

    def _get_klines_cached(
        self,
        symbol: str,
        category: str,
        interval: str,
        limit: int,
        ttl: float,
    ) -> list[list] | None:
        """
        Возвращает klines из кэша или запрашивает через REST.

        TTL: 1H — 3600с, 1D — 86400с. Если данных в кэше нет или они
        устарели — идём в REST. Ошибки REST не кэшируются.
        """
        if interval == "60":
            cache = self._klines_1h_cache
        elif interval == "D":
            cache = self._klines_1d_cache
        else:
            # Для нестандартных интервалов кэш не ведём — прямой запрос
            return self.client.get_klines(symbol, category, interval, limit)

        now = time.time()
        key = (symbol, category)
        with self._klines_cache_lock:
            entry = cache.get(key)
            if entry is not None and (now - entry[0]) < ttl:
                return entry[1]

        data = self.client.get_klines(symbol, category, interval, limit)
        if data:
            with self._klines_cache_lock:
                cache[key] = (now, data)
        return data

    # ==================== WS-КОЛБЭК ====================

    def _on_ticker_update(self, symbol: str, price: float, volume_24h: float) -> None:
        """
        Колбэк из WS-потока: пришёл новый тикер по символу.

        Находит Asset (по кэшу или из alerts_manager — fallback на гонку),
        проверяет кроссы, обновляет prev_price.
        """
        # Ищем Asset
        with self._cache_lock:
            asset = self._assets_by_symbol.get(symbol)

        if asset is None:
            # Fallback: возможно, алерт только что добавили, а refresh ещё не прошёл.
            # Или символ есть в alerts.json, но WS подписался раньше, чем обновился кэш.
            for a in self.alerts_manager.get_all_alerts():
                if a.symbol == symbol:
                    asset = a
                    with self._cache_lock:
                        self._assets_by_symbol[symbol] = a
                    break

        if asset is None:
            # Нет алертов для этого символа — игнорируем.
            # Возможно, символ ещё в _subscribed (удаляют алерт), это нормально.
            return

        state = self.states.get(symbol)
        if state is None:
            state = AssetState()
            self.states[symbol] = state

        ticker = TickerData(price=price, volume_24h=volume_24h)
        self._dispatch_alert(asset, ticker, state)

    def _dispatch_alert(
        self, asset: Asset, ticker: TickerData, state: AssetState
    ) -> None:
        """
        Решает, где обрабатывать алерт: в текущем потоке или в воркере.

        Воркер получает снимок prev_price и последний тикер. Если по символу
        уже есть необработанный алерт, prev_price сохраняется от самого
        первого тика, чтобы не потерять пересечение, а тикер — самый свежий.
        """
        prev = state.prev_price

        if self.process_inline:
            try:
                self._check_price_cross(
                    asset, ticker, state, prev_price=prev
                )
            except Exception as e:
                logger.error(
                    f"Ошибка в _check_price_cross({asset.symbol}): {e}",
                    exc_info=True,
                )
            state.prev_price = ticker.price
            state.prev_volume = ticker.volume_24h
            return

        state.prev_price = ticker.price
        state.prev_volume = ticker.volume_24h
        if prev is not None:
            self._enqueue_alert(asset, ticker, state, prev)

    def _enqueue_alert(
        self,
        asset: Asset,
        ticker: TickerData,
        state: AssetState,
        prev_price: float,
    ) -> None:
        """Ставит алерт в очередь (с коалесценцией по символу)."""
        symbol = asset.symbol
        with self._pending_lock:
            existing = self._pending_alerts.get(symbol)
            if existing is not None:
                # Оставляем самый первый prev_price — иначе потеряем кросс.
                self._pending_alerts[symbol] = (
                    asset, ticker, state, existing[3],
                )
                return
            self._pending_alerts[symbol] = (
                asset, ticker, state, prev_price,
            )

        self._ensure_worker()
        self._alert_queue.put(symbol)

    def _ensure_worker(self) -> None:
        with self._pending_lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._worker_stop.clear()
            self._worker_thread = threading.Thread(
                target=self._alert_worker_loop,
                name="MonitorAlertWorker",
                daemon=True,
            )
            self._worker_thread.start()

    def _alert_worker_loop(self) -> None:
        while not self._worker_stop.is_set():
            try:
                symbol = self._alert_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if symbol is None:
                break

            with self._pending_lock:
                item = self._pending_alerts.pop(symbol, None)
            if item is None:
                continue

            asset, ticker, state, prev_price = item
            try:
                self._check_price_cross(
                    asset, ticker, state, prev_price=prev_price
                )
            except Exception as e:
                logger.error(
                    f"Ошибка обработки алерта {symbol}: {e}",
                    exc_info=True,
                )

    def _stop_alert_worker(self) -> None:
        self._worker_stop.set()
        self._alert_queue.put(None)
        thread = self._worker_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    # ==================== ОБНОВЛЕНИЕ ПОДПИСОК ====================

    def _refresh_subscriptions(self) -> None:
        """
        Перечитывает alerts.json, обновляет:
          - набор подписок WS,
          - кэш _assets_by_symbol.

        states не трогаем — см. комментарий в шапке модуля.
        """
        self.alerts_manager.load()
        assets = self.alerts_manager.get_all_alerts()

        new_cache: dict[str, Asset] = {a.symbol: a for a in assets}
        symbols = set(new_cache.keys())

        with self._cache_lock:
            self._assets_by_symbol = new_cache

        if self._ws_client is not None:
            self._ws_client.set_symbols(symbols)

        logger.debug(
            f"🔄 Подписки обновлены: {len(symbols)} символов"
        )

    def _refresh_loop(self) -> None:
        """Фоновый поток: периодический refresh подписок."""
        # Первый refresh — сразу, до старта WS.
        try:
            self._refresh_subscriptions()
        except Exception as e:
            logger.error(f"Ошибка в _refresh_subscriptions: {e}", exc_info=True)

        while not self._stop_event.is_set():
            # Ждём либо таймаут, либо stop
            if self._stop_event.wait(Config.WS_SYMBOL_REFRESH):
                break
            try:
                self._refresh_subscriptions()
            except Exception as e:
                logger.error(f"Ошибка в _refresh_subscriptions: {e}", exc_info=True)

    # ==================== REST-FALLBACK ЦИКЛ ====================

    def _poll_once(self) -> None:
        """Один цикл опроса всех активов (REST-fallback)."""
        self.alerts_manager.load()
        assets = self.alerts_manager.get_all_alerts()

        if not assets:
            return

        self._poll_count += 1
        if self._poll_count % 15 == 0:
            logger.info(f"📡 Опрос #{self._poll_count} | Активов: {len(assets)}")

        for asset in assets:
            symbol = asset.symbol
            if symbol not in self.states:
                self.states[symbol] = AssetState()

            ticker = self.client.get_ticker(symbol, asset.category)
            if not ticker:
                continue

            state = self.states[symbol]
            self._dispatch_alert(asset, ticker, state)

    # ==================== УПРАВЛЕНИЕ ====================

    def start(self) -> None:
        """
        Запускает мониторинг.

        В WS-режиме:
          - стартует фоновый поток refresh-подписок,
          - стартует WS-клиент,
          - блокирует главный поток до stop()/KeyboardInterrupt.

        В REST-режиме:
          - блокирующий цикл _poll_once() с паузой poll_interval.
        """
        self._running = True
        self._stop_event.clear()

        if not self.process_inline:
            self._ensure_worker()

        if self.use_websocket and self._ws_client is not None:
            self._start_websocket()
        else:
            self._start_rest_polling()

    def _start_websocket(self) -> None:
        logger.info(
            f"🚀 Мониторинг (WebSocket) запущен. "
            f"Кулдаун: {self.cooldown_manager.cooldown_seconds // 60}м, "
            f"Refresh подписок: {Config.WS_SYMBOL_REFRESH:.0f}с"
        )

        # Поток обновления подписок
        self._refresh_thread = threading.Thread(
            target=self._refresh_loop, name="MonitorRefresh", daemon=True
        )
        self._refresh_thread.start()

        # WS-клиент
        try:
            self._ws_client.start()
        except Exception as e:
            logger.error(f"Не удалось запустить WS-клиент: {e}", exc_info=True)
            logger.warning("⚠️ Переключаюсь на REST-fallback.")
            self.use_websocket = False
            self._start_rest_polling()
            return

        # Блокируем главный поток до остановки
        try:
            while self._running and not self._stop_event.is_set():
                self._stop_event.wait(1.0)
        except KeyboardInterrupt:
            logger.info("🛑 Мониторинг остановлен (KeyboardInterrupt)")
        finally:
            self._running = False

    def _start_rest_polling(self) -> None:
        logger.info(
            f"🚀 Мониторинг (REST) запущен. "
            f"Интервал: {self.poll_interval}s, "
            f"Кулдаун: {self.cooldown_manager.cooldown_seconds // 60}м"
        )
        try:
            while self._running and not self._stop_event.is_set():
                try:
                    self._poll_once()
                except Exception as e:
                    logger.error(f"Ошибка в цикле: {e}", exc_info=True)
                # Прерываемый sleep
                if self._stop_event.wait(self.poll_interval):
                    break
        except KeyboardInterrupt:
            logger.info("🛑 Мониторинг остановлен (KeyboardInterrupt)")
        finally:
            self._running = False

    def stop(self) -> None:
        """Останавливает мониторинг и все фоновые потоки."""
        logger.info("Мониторинг останавливается...")
        self._running = False
        self._stop_event.set()

        # Останавливаем WS-клиент
        if self._ws_client is not None:
            try:
                self._ws_client.stop()
            except Exception as e:
                logger.error(f"Ошибка остановки WS: {e}", exc_info=True)

        # Ждём refresh-поток
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            self._refresh_thread.join(timeout=5.0)

        # Останавливаем воркер алертов
        self._stop_alert_worker()

        logger.info("🛑 Мониторинг остановлен.")