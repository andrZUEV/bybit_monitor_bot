"""
Модуль технического анализа с весами, штрафами и фильтрами контекста.

Версия 4.0 (Этап 4):
- Единый источник RSI/EMA — src/utils/indicators.py
- Структура тренда через find_hh_hl (HH/HL), а не только EMA50
- Уровни через find_levels (4H / 1D)
- Risk-модуль: build_setup → RiskResult в результате оценки
- Обратная совместимость: без risk_cfg / klines_1h / klines_1d работает
  как в 3.x
"""

import logging
import time
from typing import Any

from src.core.divergence import find_divergences
from src.core.levels import (
    Level,
    TrendStructure,
    find_hh_hl,
    find_level_above,
    find_level_below,
    find_levels,
)
from src.core.risk import (
    RiskConfig,
    RiskResult,
    build_setup,
    format_reason_ru,
)
from src.utils.formatting import format_created_at, html_escape
from src.utils.indicators import (
    calculate_atr,
    calculate_ema_from_bybit,
    calculate_rsi,
    calculate_rsi_series,
)

logger = logging.getLogger(__name__)


# ==================== КОНФИГУРАЦИЯ ====================

WEIGHTS = {
    "pattern": 2.0,
    "volume": 2.0,
    "wick": 1.5,
    "close_third": 1.0,
    "rsi": 1.0,
}

PENALTIES = {
    "low_volume": -2.0,
    "rsi_against": -1.0,
    "worn_level": -1.5,
    "htf_against": -1.5,
    "old_alert": -1.0,
    "hard_filter": -2.0,
}

THRESHOLDS = {
    "strong_min": 5.5,
    "weak_min": 3.5,
    # Этап 9: порог ДОСТАВКИ отделён от порога вердикта.
    # score >= deliver_min попадает в Telegram (если прошёл hard filters),
    # даже если до weak_min не дотянул — раньше такие сигналы терялись молча.
    "deliver_min": 2.5,
    "volume_good": 1.8,
    "volume_low": 1.0,
    "alert_max_age_hours": 36,
    "worn_touches": 5,
    "touch_tolerance_pct": 0.0015,
    "touches_lookback_hours": 48,
    # Этап 9: строгое поглощение — тело ≥ 1.5× предыдущего, тень ≤ 0.5 тела.
    # Слабое поглощение всё ещё распознаётся, но даёт половину веса паттерна.
    "engulfing_body_mult": 1.5,
    "engulfing_wick_ratio": 0.5,
    "engulfing_loose_mult": 0.5,
    # Этап 4:
    "divergence_min_rsi_gap": 5.0,
    "divergence_min_price_gap_pct": 0.001,
    "divergence_max_lookback": 60,
    "levels_tolerance_pct": 0.0015,
    "levels_min_touches": 2,
    "levels_cluster_eps_pct": 0.003,
    "st_stop_lookback": 20,        # свечей 15m для поиска structure_stop
    "atr_period": 14,
    "atr_runway_mult": 2.0,        # запас хода ≥ N×ATR(1h)
}

# Периоды индикаторов
RSI_PERIOD = 14
HTF_EMA_PERIOD = 50
HTF_EMA_SLOPE_LOOKBACK = 10
VOLUME_AVG_PERIODS = 20


# ==================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ====================

def parse_klines(klines: list[list]) -> list[dict[str, float]]:
    """
    Парсит сырые klines в список словарей.
    Порядок сохраняется как есть: candles[0] — самая свежая свеча.
    """
    candles = []
    for k in klines:
        candles.append({
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
        })
    return candles


def detect_pattern(
    candle: dict[str, float],
    prev_candle: dict[str, float],
    direction: str,
) -> str | None:
    """Определяет разворотный паттерн на свече."""
    o, h, low, c = candle["open"], candle["high"], candle["low"], candle["close"]
    po, pc = prev_candle["open"], prev_candle["close"]

    body = abs(c - o)
    if body == 0:
        return None

    range_hl = h - low
    if range_hl == 0:
        return None

    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - low

    # Бычий пин-бар (молот)
    if direction == "up":
        if lower_wick >= 2 * body and upper_wick <= 0.3 * body and (c - low) / range_hl >= 0.66:
            return "bullish_pinbar"

    # Медвежий пин-бар (падающая звезда)
    elif direction == "down":
        if upper_wick >= 2 * body and lower_wick <= 0.3 * body and (c - low) / range_hl <= 0.33:
            return "bearish_pinbar"

    # Бычье поглощение
    if direction == "up":
        if pc < po and c > o and o <= pc and c >= po:
            return "bullish_engulfing"

    # Медвежье поглощение
    elif direction == "down":
        if pc > po and c < o and o >= pc and c <= po:
            return "bearish_engulfing"

    return None


def is_strict_engulfing(
    candle: dict[str, float],
    prev_candle: dict[str, float],
    direction: str,
) -> bool:
    """Строгое поглощение (Этап 9).

    Вызывается только после того, как `detect_pattern` уже вернул
    `bullish_engulfing`/`bearish_engulfing`, — то есть сам факт поглощения
    установлен. Здесь проверяется качество свечи: тело не меньше
    `engulfing_body_mult` тел предыдущей и «мешающая» тень не больше
    `engulfing_wick_ratio` собственного тела.
    """
    o, h, low, c = candle["open"], candle["high"], candle["low"], candle["close"]
    po, pc = prev_candle["open"], prev_candle["close"]

    body = abs(c - o)
    prev_body = abs(pc - po)
    if body <= 0 or prev_body <= 0:
        return False

    if body < THRESHOLDS["engulfing_body_mult"] * prev_body:
        return False

    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - low
    limit = THRESHOLDS["engulfing_wick_ratio"] * body

    if direction == "up":
        return upper_wick <= limit
    if direction == "down":
        return lower_wick <= limit
    return False


def has_wick_beyond_level(
    candle: dict[str, float], level: float, direction: str
) -> bool:
    """Проверяет, проколола ли тень уровень."""
    if direction == "up":
        return candle["low"] < level
    return candle["high"] > level


def close_in_correct_third(candle: dict[str, float], direction: str) -> bool:
    """Закрылась ли свеча в нужной трети диапазона."""
    range_hl = candle["high"] - candle["low"]
    if range_hl == 0:
        return False

    third = range_hl / 3
    if direction == "up":
        return candle["close"] >= candle["high"] - third
    return candle["close"] <= candle["low"] + third


def count_touches(
    candles: list[dict[str, float]],
    level: float,
    timeframe_minutes: int = 15,
    lookback_hours: int = 48,
) -> int:
    """
    Считает касания уровня за последние lookback_hours.

    ВАЖНО: вызывающий обязан передать достаточно свечей.
    Формула: нужно >= lookback_hours * (60 / timeframe_minutes) свечей.
    Для 15m и 48ч: 192 свечи.
    Если свечей меньше — используется всё, что есть (с предупреждением).
    """
    candles_needed = lookback_hours * (60 // timeframe_minutes)

    if len(candles) < candles_needed:
        logger.debug(
            f"count_touches: передано {len(candles)} свечей, "
            f"нужно {candles_needed} для {lookback_hours}ч. "
            f"Использую доступное."
        )
        candles_slice = candles
    else:
        candles_slice = candles[:candles_needed]

    tolerance = level * THRESHOLDS["touch_tolerance_pct"]
    touches = 0

    for candle in candles_slice:
        if candle["high"] >= (level - tolerance) and candle["low"] <= (level + tolerance):
            touches += 1

    return touches


def get_htf_trend(candles_4h: list[dict[str, float]]) -> str:
    """
    Определяет тренд на 4H по EMA50.

    ВАЖНО: candles_4h в порядке Bybit (новые первые).
    calculate_ema_from_bybit внутри разворачивает корректно.

    Возвращает: 'up' | 'down' | 'side'.
    """
    if len(candles_4h) < HTF_EMA_PERIOD + HTF_EMA_SLOPE_LOOKBACK:
        return "side"

    closes = [c["close"] for c in candles_4h]  # новые первые
    ema50 = calculate_ema_from_bybit(closes, HTF_EMA_PERIOD)  # тоже новые первые

    if len(ema50) < HTF_EMA_SLOPE_LOOKBACK:
        return "side"

    # ema50[0] — самое свежее значение
    ema_slope = ema50[0] - ema50[HTF_EMA_SLOPE_LOOKBACK - 1]
    current_price = closes[0]  # новейшая цена
    ema_value = ema50[0]

    price_above_ema = current_price > ema_value
    ema_rising = ema_slope > 0

    if price_above_ema and ema_rising:
        return "up"
    if not price_above_ema and not ema_rising:
        return "down"
    return "side"


def calc_volume_ratio(
    candles: list[dict[str, float]], periods: int = VOLUME_AVG_PERIODS
) -> float:
    """
    Отношение объёма ТЕКУЩЕЙ свечи [0] к среднему за предыдущие `periods`.

    candles[0] — текущая (незакрытая)
    candles[1:periods+1] — предыдущие закрытые
    """
    if len(candles) < periods + 1:
        return 1.0

    current_volume = candles[0]["volume"]
    avg_volume = sum(c["volume"] for c in candles[1:periods + 1]) / periods

    if avg_volume == 0:
        return 1.0

    return current_volume / avg_volume


# ==================== НОВЫЕ ХЕЛПЕРЫ ЭТАПА 4 ====================

def _calc_atr_15m(candles_15m: list[dict[str, float]]) -> float | None:
    """ATR(14) на 15m свечах. Порядок Bybit (новые первые)."""
    if len(candles_15m) < THRESHOLDS["atr_period"] + 1:
        return None
    highs = [c["high"] for c in candles_15m]
    lows = [c["low"] for c in candles_15m]
    closes = [c["close"] for c in candles_15m]
    return calculate_atr(highs, lows, closes, period=THRESHOLDS["atr_period"])


def _calc_atr_1h(candles_1h: list[dict[str, float]] | None) -> float | None:
    """ATR(14) на 1H свечах. None если данных нет."""
    if not candles_1h:
        return None
    if len(candles_1h) < THRESHOLDS["atr_period"] + 1:
        return None
    highs = [c["high"] for c in candles_1h]
    lows = [c["low"] for c in candles_1h]
    closes = [c["close"] for c in candles_1h]
    return calculate_atr(highs, lows, closes, period=THRESHOLDS["atr_period"])


def _structure_stop_15m(
    candles_15m: list[dict[str, float]],
    direction: str,
    lookback: int = 20,
) -> float | None:
    """
    Structure_stop для risk-модуля.
    'up'  → минимум low за последние `lookback` свечей (исключая текущую [0]);
    'down' → максимум high за тот же период.
    """
    if len(candles_15m) < 2:
        return None
    window = candles_15m[1:lookback + 1]
    if not window:
        return None
    if direction == "up":
        return min(c["low"] for c in window)
    if direction == "down":
        return max(c["high"] for c in window)
    return None


def _merge_levels(*groups: list[Level]) -> list[Level]:
    """
    Объединяет уровни 4H/1D: убирает изношенные и близкие дубли.

    «Сильный» уровень для TP — не изношенный (is_worn=False) и с
    минимальным числом касаний (это уже гарантирует find_levels).
    Близкие уровни (в пределах cluster_eps_pct) схлопываются в один:
    остаётся более сильный по strength.
    """
    eps = THRESHOLDS["levels_cluster_eps_pct"]
    candidates = [lv for group in groups for lv in group if not lv.is_worn]
    candidates.sort(key=lambda lv: lv.price)

    merged: list[Level] = []
    for lv in candidates:
        if merged:
            prev = merged[-1]
            if abs(lv.price - prev.price) <= prev.price * eps:
                if lv.strength > prev.strength:
                    merged[-1] = lv
                continue
        merged.append(lv)
    return merged


def _find_tp_levels(
    entry: float,
    direction: str,
    levels: list[Level],
) -> tuple[Level | None, Level | None]:
    """
    Ближайшая и следующая цели по направлению движения.

    TP1 — ближайший сильный уровень строго за entry.
    TP2 — следующий за TP1 (может быть None: тогда RR считается по TP1).
    Никаких «красивых» N×ATR: цель — только уровень.
    """
    if direction == "up":
        tp1 = find_level_above(levels, entry)
        if tp1 is None:
            return None, None
        tp2 = find_level_above(levels, tp1.price)
        return tp1, tp2

    tp1 = find_level_below(levels, entry)
    if tp1 is None:
        return None, None
    tp2 = find_level_below(levels, tp1.price)
    return tp1, tp2


# ==================== ГЛАВНАЯ ФУНКЦИЯ ОЦЕНКИ ====================

def evaluate_alert(
    symbol: str,
    level: float,
    direction: str,
    current_price: float,
    alert_created_at: float,
    klines_15m: list[list],
    klines_4h: list[list],
    klines_1h: list[list] | None = None,
    klines_1d: list[list] | None = None,
    *,
    risk_cfg: RiskConfig | None = None,
) -> dict[str, Any]:
    """
    Оценивает алерт. Версия 4.0 — с интегрированным risk-модулем.

    Args:
        klines_15m: рабочий ТФ (Bybit-порядок, новые первые).
        klines_4h: старший ТФ для тренда и уровней.
        klines_1h: опциональный 1H для ATR-1h.
        klines_1d: опциональный 1D для «бетонных» уровней.
        risk_cfg: если задан → собираем RiskResult (Entry/SL/TP1/TP2/RR/size).

    Returns:
        Прежний dict + новые ключи:
          - "structure": TrendStructure | None
          - "levels_4h": list[Level]
          - "levels_1d": list[Level]
          - "divergence": dict | None
          - "risk": RiskResult | None
          - "hard_filter": str | None      (reason если valid=False)
          - "hard_filter_ru": str | None   (перевод)
    """
    candles_15m = parse_klines(klines_15m)
    candles_4h = parse_klines(klines_4h)
    candles_1h = parse_klines(klines_1h) if klines_1h else None

    # значения по умолчанию для пустого результата
    empty = {
        "score": 0.0,
        "verdict": "❌ None",
        "signals": ["Недостаточно данных"],
        "filters": [],
        "vol_ratio": 0.0,
        "rsi": None,
        "touches": 0,
        "htf_trend": "side",
        "age_hours": 0,
        "pattern": None,
        "pattern_strict": None,
        "strength_score": 0,
        "details": ["Недостаточно данных"],
        "structure": None,
        "levels_4h": [],
        "levels_1d": [],
        "divergence": [],
        "risk": None,
        "hard_filter": None,
        "hard_filter_ru": None,
        # Расширенные поля для AlertHistory (5.2.2)
        "candle_ts": 0,
        "candle": {},
        "prev_candle": {},
        "body_size": 0.0,
        "upper_wick": 0.0,
        "lower_wick": 0.0,
        "body_to_range_ratio": 0.0,
        "close_position": "middle",
        "close_pos_ratio": 0.5,
        "pattern_score": 0.0,
        "pattern_reason": "",
        "volume_score": 0.0,
        "rsi_score": 0.0,
        "wick_beyond_level": False,
        "close_in_correct_third": False,
        "htf_against": False,
        "atr_value": None,
    }

    if len(candles_15m) < 3:
        return empty

    last_closed = candles_15m[1]
    prev_closed = candles_15m[2]
    # ---- Сырые данные свечи для AlertHistory (5.2.2) ----
    _o, _h, _l, _c = (
        last_closed["open"], last_closed["high"],
        last_closed["low"], last_closed["close"],
    )
    _body_size = abs(_c - _o)
    _range = _h - _l
    _upper_wick = _h - max(_o, _c)
    _lower_wick = min(_o, _c) - _l
    _body_to_range_ratio = (_body_size / _range) if _range > 0 else 0.0
    _close_pos_ratio = ((_c - _l) / _range) if _range > 0 else 0.5

    if _close_pos_ratio >= 2 / 3:
        _close_position = "upper"
    elif _close_pos_ratio <= 1 / 3:
        _close_position = "lower"
    else:
        _close_position = "middle"

    _candle_ts = int(klines_15m[1][0]) if klines_15m and len(klines_15m) > 1 else 0
    _candle_dict = {
        "open": _o, "high": _h, "low": _l, "close": _c,
        "volume": last_closed["volume"],
    }
    _prev_candle_dict = {
        "open": prev_closed["open"],
        "high": prev_closed["high"],
        "low": prev_closed["low"],
        "close": prev_closed["close"],
    }

    score = 0.0
    signals: list[str] = []
    filters: list[str] = []

    # 1. Паттерн
    pattern = None
    if direction in ("up", "down"):
        pattern = detect_pattern(last_closed, prev_closed, direction)
    pattern_names = {
        "bullish_pinbar": "Пин-бар (молот)",
        "bearish_pinbar": "Пин-бар (звезда)",
        "bullish_engulfing": "Бычье поглощение",
        "bearish_engulfing": "Медвежье поглощение",
    }

    pattern_score = 0.0
    pattern_strict: bool | None = None
    if pattern:
        pattern_score = WEIGHTS["pattern"]
        # Этап 9: поглощение без запаса по телу и с длинной тенью — половина веса.
        if pattern.endswith("_engulfing"):
            pattern_strict = is_strict_engulfing(last_closed, prev_closed, direction)
            if not pattern_strict:
                pattern_score = round(
                    WEIGHTS["pattern"] * THRESHOLDS["engulfing_loose_mult"], 2,
                )
        score += pattern_score
        pattern_label = pattern_names.get(pattern, pattern)
        if pattern_strict is False:
            pattern_label = f"{pattern_label} (слабое)"
        signals.append(f"Паттерн: {pattern_label} +{pattern_score}")
        pattern_reason = (
            f"{pattern}: body={_body_size:.4g}, "
            f"lower_wick={_lower_wick:.4g}, upper_wick={_upper_wick:.4g}, "
            f"body_to_range={_body_to_range_ratio:.2f}, "
            f"strict={pattern_strict}"
        )
    else:
        signals.append("Паттерн: нет")
        pattern_reason = (
            f"no pattern: body_to_range_ratio={_body_to_range_ratio:.2f}, "
            f"lower_wick={_lower_wick:.4g}, upper_wick={_upper_wick:.4g}"
        )

    # 2. Объём
    vol_ratio = calc_volume_ratio(candles_15m, periods=VOLUME_AVG_PERIODS)
    volume_score = 0.0
    if vol_ratio >= THRESHOLDS["volume_good"]:
        volume_score = WEIGHTS["volume"]
        score += volume_score
        signals.append(f"Объём: {vol_ratio:.1f}x +{volume_score}")
    elif vol_ratio < THRESHOLDS["volume_low"]:
        volume_score = PENALTIES["low_volume"]
        score += volume_score
        signals.append(f"Объём: {vol_ratio:.1f}x (штраф) {volume_score}")
    else:
        signals.append(f"Объём: {vol_ratio:.1f}x (нейтрально)")

    # 3. Тень
    # Блок 3 — тень
    if direction == "any":
        wick_ok = (
            last_closed["low"] < level or last_closed["high"] > level
        )
    else:
        wick_ok = has_wick_beyond_level(last_closed, level, direction)
    wick_beyond_level = wick_ok  # для AlertRecord
    if wick_ok:
        score += WEIGHTS["wick"]
        signals.append(f"Тень за уровнем: да +{WEIGHTS['wick']}")
    else:
        signals.append("Тень за уровнем: нет")

    # Блок 4 — закрытие в трети
    if direction == "any":
        close_in_correct_third_flag = False
        signals.append("Закрытие в трети: — (any)")
    elif close_in_correct_third(last_closed, direction):
        close_in_correct_third_flag = True
        score += WEIGHTS["close_third"]
        signals.append(f"Закрытие: правильная треть +{WEIGHTS['close_third']}")
    else:
        close_in_correct_third_flag = False
        signals.append("Закрытие: не в нужной трети")

    # Блок 5 - RSI
    closes_15m = [c["close"] for c in candles_15m]   # ← ВСТАВИТЬ ЭТУ СТРОКУ
    rsi = calculate_rsi(closes_15m, period=RSI_PERIOD)
    rsi_score = 0.0
    if rsi is not None:
        if direction == "any":
            signals.append(f"RSI: {rsi:.1f} (any — нейтрально)")
        else:
            rsi_ok = (direction == "up" and rsi < 40) or (direction == "down" and rsi > 60)
            rsi_against = (direction == "up" and rsi > 60) or (direction == "down" and rsi < 40)
            if rsi_ok:
                rsi_score = WEIGHTS["rsi"]
                score += rsi_score
                signals.append(f"RSI: {rsi:.1f} (в зоне) +{rsi_score}")
            elif rsi_against:
                rsi_score = PENALTIES["rsi_against"]
                score += rsi_score
                signals.append(f"RSI: {rsi:.1f} (против) {rsi_score}")
            else:
                signals.append(f"RSI: {rsi:.1f} (нейтрально)")
    else:
        signals.append("RSI: нет данных")

    divergence_info: list[dict] = []
    if rsi is not None:
        rsi_series = calculate_rsi_series(closes_15m, period=RSI_PERIOD)

        # Дивергенция ищется ВСЕГДА, независимо от направления алерта.
        # 'any' → обе (bullish + bearish), 'up'/'down' → только своя.
        div_direction = "any" if direction == "any" else direction
        divs = find_divergences(
            closes_15m, rsi_series, div_direction,
            min_rsi_gap=THRESHOLDS["divergence_min_rsi_gap"],
            min_price_gap_pct=THRESHOLDS["divergence_min_price_gap_pct"],
            max_lookback=THRESHOLDS["divergence_max_lookback"],
        )

        if divs:
            for d in divs:
                divergence_info.append({
                    "kind": d.kind,
                    "rsi_gap": round(d.rsi_gap, 1),
                    "price_gap_pct": round(d.price_gap_pct * 100, 2),
                    "age_bars": d.age_bars,
                })

            # +1.5 — только если есть дивергенция «в сторону» алерта
            # (для 'any' — не даём, это индикатор, см. решение)
            own_kind = {"up": "bullish", "down": "bearish"}.get(direction)
            if own_kind and any(d["kind"] == own_kind for d in divergence_info):
                score += 1.5
                d = next(d for d in divergence_info if d["kind"] == own_kind)
                signals.append(
                    f"RSI-дивергенция ({own_kind}), gap {d['rsi_gap']:.0f}, "
                    f"{d['age_bars']} бар. +1.5"
                )
                # Если при этом нашлась и вторая (для 'up' — bearish, и наоборот) —
                # покажем её отдельно как индикатор
                for d in divergence_info:
                    if d["kind"] != own_kind:
                        signals.append(
                            f"RSI-дивергенция ({d['kind']}, индикатор), "
                            f"gap {d['rsi_gap']:.0f}, {d['age_bars']} бар."
                        )
            else:
                # direction == "any" ИЛИ (up/down, но нашлась только «чужая»)
                for d in divergence_info:
                    signals.append(
                        f"RSI-дивергенция ({d['kind']}, индикатор), "
                        f"gap {d['rsi_gap']:.0f}, {d['age_bars']} бар."
                    )
        else:
            signals.append("RSI-дивергенция: нет")

    # 7. Касания уровня (legacy)
    touches = count_touches(
        candles_15m, level,
        timeframe_minutes=15,
        lookback_hours=THRESHOLDS["touches_lookback_hours"],
    )
    worn_level_flag = touches >= THRESHOLDS["worn_touches"]
    if worn_level_flag:
        # НЕ штрафуем score — worn_level теперь hard_filter (см. блок 11).
        filters.append(
            f"⛔ Уровень изношен ({touches} касаний) — hard_filter"
        )
    else:
        filters.append(f"Уровень свежий ({touches} касаний)")

    # 8. Уровни 4H/1D (новое)
    levels_4h: list[Level] = []
    levels_1d: list[Level] = []
    if klines_4h:
        levels_4h = find_levels(
            klines_4h, source_tf="240",
            tolerance_pct=THRESHOLDS["levels_tolerance_pct"],
            min_touches=THRESHOLDS["levels_min_touches"],
            worn_touches=THRESHOLDS["worn_touches"],
            cluster_eps_pct=THRESHOLDS["levels_cluster_eps_pct"],
        )
    if klines_1d:
        levels_1d = find_levels(
            klines_1d, source_tf="D",
            tolerance_pct=THRESHOLDS["levels_tolerance_pct"],
            min_touches=THRESHOLDS["levels_min_touches"],
            worn_touches=THRESHOLDS["worn_touches"],
            cluster_eps_pct=THRESHOLDS["levels_cluster_eps_pct"],
        )
    if levels_4h:
        filters.append(f"Уровней 4H: {len(levels_4h)}")
    if levels_1d:
        filters.append(f"Уровней 1D: {len(levels_1d)}")

        # 9. Структура тренда (новое) + legacy htf_trend
    structure: TrendStructure | None = None
    htf_trend_legacy = get_htf_trend(candles_4h)

    if klines_4h:
        structure = find_hh_hl(
            klines_4h, lookback=min(len(klines_4h), 100),
        )

    # 4H-тренд для risk: up/down/side → long/short/None
    trend_4h_dir: str | None = None
    if structure and structure.direction == "up":
        trend_4h_dir = "long"
    elif structure and structure.direction == "down":
        trend_4h_dir = "short"

    htf_against_flag = False
    if structure and structure.direction != "side":
        if direction == "any":
            filters.append(f"4H структура: {structure.direction} (any)")
        else:
            against = (
                (direction == "up" and structure.direction == "down")
                or (direction == "down" and structure.direction == "up")
            )
            htf_against_flag = against
            if against:
                # НЕ штрафуем score — trend_conflict теперь в risk (hard_filter).
                filters.append("⛔ 4H против направления — учитывается в risk")
            else:
                filters.append(f"4H структура: {structure.direction} (согласовано)")
    else:
        filters.append(f"4H структура: side (legacy EMA: {htf_trend_legacy})")

    # 10. Возраст алерта
    age_hours = max(0, (time.time() - alert_created_at) / 3600)
    if age_hours > THRESHOLDS["alert_max_age_hours"]:
        score += PENALTIES["old_alert"]
        filters.append(f"Алерт старый ({age_hours:.0f}ч) {PENALTIES['old_alert']}")
    else:
        filters.append(f"Возраст алерта: {age_hours:.0f}ч")

    # 11. Risk-модуль (новое, только если передан risk_cfg)
    risk_result: RiskResult | None = None
    hard_filter: str | None = None
    hard_filter_ru: str | None = None

    # ── Приоритет hard_filter #1: worn_level (главнее risk) ──
    # Если уровень изношен — не считаем сделку по стратегии.
    # Risk может ошибиться (структура красивая, но уровень мёртвый).
    if worn_level_flag:
        hard_filter = "worn_level"
        hard_filter_ru = "Уровень изношен (много касаний)"
        # штраф НЕ применяем — только hard_filter

    atr_for_history: float | None = None
    if risk_cfg is not None:
        atr_15m = _calc_atr_15m(candles_15m)
        if direction == "any":
            filters.append("Risk не считается для direction='any'")
        else:
            atr_1h = _calc_atr_1h(candles_1h)
            # Один ATR на весь план: 1H, если есть, иначе рабочий 15m.
            atr = atr_1h if (atr_1h is not None and atr_1h > 0) else atr_15m

            if atr and atr > 0:
                risk_dir = "long" if direction == "up" else "short"
                structure_stop = _structure_stop_15m(
                    candles_15m, direction,
                    lookback=THRESHOLDS["st_stop_lookback"],
                )
                entry = current_price

                tp1_level, tp2_level = _find_tp_levels(
                    entry, direction,
                    _merge_levels(levels_4h, levels_1d),
                )

                if tp1_level is None:
                    # Цели нет — сделку не строим. Никаких ATR-фолбэков.
                    risk_result = RiskResult(
                        entry=entry, stop=0.0, tp1=0.0, tp2=None,
                        rr=0.0, rr_tp1=0.0, size=0.0, risk_amount=0.0,
                        runway_atr=0.0, valid=False, reason="no_target",
                    )
                else:
                    risk_result = build_setup(
                        entry=entry,
                        structure_stop=structure_stop,
                        atr=atr,
                        direction=risk_dir,
                        tp1=tp1_level.price,
                        tp2=tp2_level.price if tp2_level else None,
                        cfg=risk_cfg,
                        trend_4h=trend_4h_dir,
                    )

                if not risk_result.valid:
                # Risk нашёл hard_filter, но НЕ перезатираем уже установленный worn_level
                    if hard_filter is None:
                        hard_filter = risk_result.reason or "unknown"
                        hard_filter_ru = format_reason_ru(hard_filter)
                        score += PENALTIES["hard_filter"]
                        filters.append(
                            f"⛔ Hard filter: {hard_filter_ru} "
                            f"({PENALTIES['hard_filter']})"
                        )
                    else:
                        filters.append(
                            f"⛔ Risk тоже против ({risk_result.reason}), "
                            f"но hard_filter уже: {hard_filter}"
                    )
            else:
                filters.append("ATR недоступен → risk не посчитан")

        atr_for_history = atr_15m   # сохраняем для AlertRecord

    # 12. Вердикт
    if score >= THRESHOLDS["strong_min"]:
        verdict = "💪 Strong"
    elif score >= THRESHOLDS["weak_min"]:
        verdict = "⚠️ Weak"
    elif score >= THRESHOLDS["deliver_min"]:
        # Этап 9: раньше этот диапазон схлопывался в "❌ None" и не доставлялся.
        verdict = "🟡 Marginal"
    else:
        verdict = "❌ None"

    return {
        "score": round(score, 1),
        "verdict": verdict,
        "signals": signals,
        "filters": filters,
        "vol_ratio": vol_ratio,
        "rsi": round(rsi, 1) if rsi else None,
        "touches": touches,
        "htf_trend": htf_trend_legacy,
        "age_hours": round(age_hours, 1),
        "pattern": pattern,
        "pattern_strict": pattern_strict,
        "strength_score": max(0, int(score)),
        "details": signals + filters,
        # Этап 4:
        "structure": structure,
        "levels_4h": levels_4h,
        "levels_1d": levels_1d,
        "divergence": divergence_info,
        "risk": risk_result,
        "hard_filter": hard_filter,
        "hard_filter_ru": hard_filter_ru,
        # ---- Расширенные поля для AlertHistory (5.2.2) ----
        "candle_ts": _candle_ts,
        "candle": _candle_dict,
        "prev_candle": _prev_candle_dict,
        "body_size": _body_size,
        "upper_wick": _upper_wick,
        "lower_wick": _lower_wick,
        "body_to_range_ratio": _body_to_range_ratio,
        "close_position": _close_position,
        "close_pos_ratio": _close_pos_ratio,
        "pattern_score": pattern_score,
        "pattern_reason": pattern_reason,
        "volume_score": volume_score,
        "rsi_score": rsi_score,
        "wick_beyond_level": wick_beyond_level,
        "close_in_correct_third": close_in_correct_third_flag,
        "htf_against": htf_against_flag,
        "atr_value": atr_for_history,
        "worn_level": worn_level_flag,
    }


def format_alert_message(
    symbol: str,
    level: float,
    direction: str,
    current_price: float,
    evaluation: dict[str, Any],
    setup_note: str = "",
    probability_line: str | None = None,
    level_label: str | None = None,
    alert_created_at: float | None = None,
    scenario: str = "",
) -> str:
    """
    Форматирует сообщение алерта в HTML для Telegram.

    Версия 4.5.1:
      - плашка ⛔ Hard filter в начале;
      - секция 📐 План сделки: Entry / SL / TP1 / TP2 / RR / size;
      - структура тренда 4H: up (HH+HL);
      - топ-3 уровня 4H.

    Все динамические строки (hard_filter_ru, signals, filters, setup_note)
    проходят через html_escape — иначе `<` в тексте ломает Telegram.
    """
    cross_text = {
        "up":   "🟢 СНИЗУ ВВЕРХ",
        "down": "🔴 СВЕРХУ ВНИЗ",
        "any":  "⚪️ ПЕРЕСЕЧЕНИЕ",
    }.get(direction, "⚪️ ПЕРЕСЕЧЕНИЕ")
    lines: list[str] = []

    # 0. Hard filter — плашка сверху
    hard_filter_ru = evaluation.get("hard_filter_ru")
    if hard_filter_ru:
        lines.append(
            f"⛔ <b>СДЕЛКА НЕ ПО СТРАТЕГИИ:</b> {html_escape(hard_filter_ru)}"
        )
        lines.append("")

    # 1. Шапка
    lines.append(f"🚨 <b>Price Alert: {html_escape(symbol)}</b>")
    level_text = level_label if level_label else f"{level:,.2f}"
    lines.append(f"Уровень: <code>{level_text}</code> | {cross_text}")
    lines.append(f"💰 Цена: <code>{current_price:,.2f}</code>")
    if alert_created_at is not None:
        lines.append(f"🕒 Добавлен: {format_created_at(alert_created_at)}")
    if scenario:
        lines.append(f"🎯 <b>Сценарий:</b> {html_escape(scenario)}")

    # 2. План сделки
    risk = evaluation.get("risk")
    if risk is not None and risk.reason == "no_target":
        lines.append("")
        lines.append("📐 <b>План сделки:</b> нет цели (уровень не найден)")
    elif risk is not None:
        lines.append("")
        lines.append("📐 <b>План сделки:</b>")
        lines.append(f"  Entry: <code>{risk.entry:,.2f}</code>")
        lines.append(f"  SL:    <code>{risk.stop:,.2f}</code>")
        lines.append(
            f"  TP1:   <code>{risk.tp1:,.2f}</code>  (RR {risk.rr_tp1:.2f})"
        )
        if risk.tp2 is not None:
            lines.append(
                f"  TP2:   <code>{risk.tp2:,.2f}</code>  (RR {risk.rr:.2f})"
            )
        else:
            lines.append(f"  RR:    {risk.rr:.2f}  (по TP1 — TP2 нет)")
        lines.append(
            f"  Size:  <code>{risk.size:.4f}</code>  "
            f"(риск ${risk.risk_amount:,.2f})"
        )
        lines.append(
            f"  Runway: {risk.runway_atr:.1f}×ATR  |  "
            f"valid: {'✅' if risk.valid else '⛔'}"
        )

    # 3. Структура 4H
    structure = evaluation.get("structure")
    if structure is not None:
        marks = []
        if structure.hh:
            marks.append("HH")
        if structure.hl:
            marks.append("HL")
        if structure.lh:
            marks.append("LH")
        if structure.ll:
            marks.append("LL")
        mark_str = "+".join(marks) if marks else "—"
        lines.append(f"📈 4H структура: <b>{structure.direction}</b> ({mark_str})")

    # 4. Уровни 4H (топ-3)
    levels_4h = evaluation.get("levels_4h") or []
    if levels_4h:
        lines.append("")
        lines.append("🎯 <b>Уровни 4H (топ-3):</b>")
        for lv in levels_4h[:3]:
            mirror = " 🔄" if lv.is_mirror else ""
            worn = " ⚠️" if lv.is_worn else ""
            lines.append(
                f"  <code>{lv.price:,.2f}</code>  "
                f"({lv.touches} кас.){mirror}{worn}"
            )

    # 5. Подтверждения
    lines.append("")
    lines.append("📊 <b>Подтверждения:</b>")
    for signal in evaluation.get("signals", []):
        lines.append(f"• {html_escape(signal)}")

    # 5.5. Дивергенции (отдельная секция)
    divs = evaluation.get("divergence") or []
    if divs:
        lines.append("")
        lines.append("🧭 <b>Дивергенции:</b>")
        for d in divs:
            kind_ru = "бычья" if d["kind"] == "bullish" else "медвежья"
            lines.append(
                f"  • {kind_ru} — gap RSI {d['rsi_gap']:.0f}, "
                f"цена {d['price_gap_pct']:.2f}%, {d['age_bars']} бар."
            )

    # 6. Фильтры
    lines.append("")
    lines.append("🔍 <b>Фильтры:</b>")
    for f in evaluation.get("filters", []):
        lines.append(f"• {html_escape(f)}")

    # 6.5. История вероятности (Reversal diary)
    if probability_line:
        lines.append("")
        lines.append(probability_line)

    # 7. Итог
    lines.append("")
    lines.append(f"<b>Итого: {evaluation['score']}  →  {evaluation['verdict']}</b>")

    if setup_note:
        lines.append(f"📝 <b>Сетап:</b> <code>{html_escape(setup_note)}</code>")

    return "\n".join(lines)


# ==================== СТАРЫЕ ОБЁРТКИ (обратная совместимость) ====================

def analyze_candle_confirmation(
    klines: list[list],
    level: float,
    direction: str,
    volume_ratio: float = 0.0,
    interval_minutes: int = 15,
) -> dict[str, Any]:
    """Старая функция. Делегирует в evaluate_alert."""
    klines_4h = klines[:30] if len(klines) >= 30 else klines

    return evaluate_alert(
        symbol="UNKNOWN",
        level=level,
        direction=direction,
        current_price=float(klines[0][4]) if klines else 0.0,
        alert_created_at=time.time(),
        klines_15m=klines,
        klines_4h=klines_4h,
    )


def format_confirmation_message(analysis: dict[str, Any]) -> str:
    """Старая функция. Делегирует в format_alert_message."""
    return format_alert_message(
        symbol="UNKNOWN",
        level=0.0,
        direction="up",
        current_price=0.0,
        evaluation=analysis,
    )