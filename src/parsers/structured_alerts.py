"""
Парсер структурированных («сложных») алертов из сообщения или файла.

Два входных формата (правила — docs/ALERTS_FORMAT.md):
  1. Текстовая карточка: заголовок ``=== ALERT ===`` и строки ``key: value``.
     Несколько карточек — несколько заголовков. Допускается обрамление
     в markdown-код ```````alert``````` / ```````text```````.
  2. JSON: один объект алерта, массив объектов или {"alerts": [...]}.

Старый быстрый формат ``SYMBOL PRICE DIR [NOTE]`` обрабатывает mass_add.py;
этот модуль его не перехватывает (parse_structured_text вернёт None).
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.core.alerts import MAX_NOTE_LENGTH, MAX_SCENARIO_LENGTH
from src.parsers.mass_add import normalize_direction, normalize_symbol

# Защита от случайной загрузки огромного файла/пакета через Telegram.
MAX_IMPORT_ALERTS = 100
MAX_IMPORT_FILE_BYTES = 256 * 1024
SUPPORTED_FILE_SUFFIXES = (".json", ".txt", ".md")

_ALLOWED_FIELDS = frozenset({
    "symbol", "direction", "price", "price_low", "price_high", "zone",
    "scenario", "note", "category",
})
_CARD_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:={2,}\s*)?ALERT(?:\s*={2,})?\s*$",
    re.IGNORECASE,
)
_FENCE_LINE_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*$")
_ZONE_SEP_RE = re.compile(r"\s*[-–—]\s*")


@dataclass(frozen=True)
class StructuredAlert:
    """Проверенная карточка алерта, готовая к AlertsManager.add_alert."""
    symbol: str
    price: float
    direction: str
    scenario: str
    setup_note: str = ""
    category: str = "linear"
    price_low: float | None = None
    price_high: float | None = None

    def price_label(self) -> str:
        if self.price_low is not None and self.price_high is not None:
            return f"{self.price_low:,.2f}–{self.price_high:,.2f}"
        return f"{self.price:,.2f}"


@dataclass(frozen=True)
class AlertParseIssue:
    """Ошибка одной карточки/поля. Карточка с ошибкой не сохраняется целиком."""
    location: str
    message: str


@dataclass
class StructuredParseResult:
    valid: list[StructuredAlert] = field(default_factory=list)
    errors: list[AlertParseIssue] = field(default_factory=list)


# ==================== ОПРЕДЕЛЕНИЕ ФОРМАТА ====================

def _looks_like_json(text: str) -> bool:
    stripped = text.lstrip("\ufeff \t\r\n")
    return stripped.startswith("{") or stripped.startswith("[")


def _contains_header(text: str) -> bool:
    return any(_CARD_HEADER_RE.match(line) for line in text.splitlines())


def _extract_fenced_blocks(text: str) -> list[str]:
    """Возвращает содержимое блоков ```...``` (язык после ``` игнорируется)."""
    blocks: list[str] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if _FENCE_LINE_RE.match(line):
            if current is None:
                current = []
            else:
                blocks.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    if current is not None:
        # Незакрытый блок — всё равно пробуем разобрать, чтобы вернуть понятную ошибку.
        blocks.append("\n".join(current))
    return blocks


def parse_structured_text(text: str) -> StructuredParseResult | None:
    """Разбирает структурированный алерт из текста Telegram-сообщения.

    None — это не структурированный формат (нужно отдать старый быстрый парсер).
    Иначе — результат с valid/errors; errors не дают молча упасть в «не понял».
    """
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.lstrip("\ufeff")
    fenced = _extract_fenced_blocks(raw)
    if fenced:
        sources = [
            block for block in fenced
            if _looks_like_json(block) or _contains_header(block)
        ]
        if not sources:
            return None
    else:
        stripped = raw.strip()
        if not (_looks_like_json(stripped) or _contains_header(raw)):
            return None
        sources = [raw]

    result = StructuredParseResult()
    for source in sources:
        if _looks_like_json(source):
            part = parse_structured_json_text(source)
        else:
            part = _parse_cards(source)
        result.valid.extend(part.valid)
        result.errors.extend(part.errors)

    total_valid = len(result.valid)
    if total_valid > MAX_IMPORT_ALERTS:
        result.valid = []
        result.errors.append(AlertParseIssue(
            "Импорт",
            f"слишком много алертов: {total_valid} (максимум {MAX_IMPORT_ALERTS} за один раз)",
        ))
    return result


def parse_structured_file(filename: str, content: bytes) -> StructuredParseResult:
    """Разбирает файл .json / .txt / .md в кодировке UTF-8 (BOM допустим)."""
    result = StructuredParseResult()
    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED_FILE_SUFFIXES:
        result.errors.append(AlertParseIssue(
            "Файл",
            "поддерживаются только .json, .txt и .md",
        ))
        return result
    if len(content) > MAX_IMPORT_FILE_BYTES:
        limit_kb = MAX_IMPORT_FILE_BYTES // 1024
        result.errors.append(AlertParseIssue(
            "Файл", f"слишком большой (максимум {limit_kb} КБ)",
        ))
        return result
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        result.errors.append(AlertParseIssue("Файл", "кодировка должна быть UTF-8"))
        return result
    if not text.strip():
        result.errors.append(AlertParseIssue("Файл", "файл пуст"))
        return result

    if suffix == ".json":
        return parse_structured_json_text(text)
    if not _contains_header(text):
        result.errors.append(AlertParseIssue(
            "Файл", "не найден заголовок карточки === ALERT ===",
        ))
        return result
    return _parse_cards(text)


# ==================== ТЕКСТОВЫЕ КАРТОЧКИ ====================

def _parse_cards(text: str) -> StructuredParseResult:
    result = StructuredParseResult()
    cards: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or _FENCE_LINE_RE.match(line):
            continue
        if _CARD_HEADER_RE.match(line):
            if current is not None:
                cards.append(current)
            current = {"line_no": line_no, "fields": {}, "syntax": []}
            continue
        if current is None:
            # Текст до первого заголовка (например, пояснение ИИ) игнорируем.
            continue
        if ":" not in line:
            current["syntax"].append((line_no, "строка не в формате key: value"))
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        if key not in _ALLOWED_FIELDS:
            current["syntax"].append((line_no, f"неизвестное поле {key!r}"))
            continue
        if key in current["fields"]:
            current["syntax"].append((line_no, f"поле {key!r} указано дважды"))
            continue
        current["fields"][key] = value.strip()
    if current is not None:
        cards.append(current)

    if not cards:
        result.errors.append(AlertParseIssue("Текст", "не найдена ни одна карточка ALERT"))
        return result
    if len(cards) > MAX_IMPORT_ALERTS:
        result.errors.append(AlertParseIssue(
            "Импорт",
            f"слишком много алертов: {len(cards)} (максимум {MAX_IMPORT_ALERTS} за один раз)",
        ))
        return result

    for idx, card in enumerate(cards, start=1):
        location = f"Карточка {idx} (строка {card['line_no']})"
        if card["syntax"]:
            for line_no, message in card["syntax"]:
                result.errors.append(AlertParseIssue(location, f"строка {line_no}: {message}"))
            continue
        alert, issues = _build_alert(card["fields"], location)
        if alert is not None:
            result.valid.append(alert)
        result.errors.extend(issues)
    return result


# ==================== JSON ====================

def parse_structured_json_text(text: str) -> StructuredParseResult:
    """Разбирает JSON: объект, массив объектов или {"alerts": [...]}."""
    result = StructuredParseResult()
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError as e:
        result.errors.append(AlertParseIssue(
            "JSON", f"ошибка синтаксиса: {e.msg} (строка {e.lineno}, столбец {e.colno})",
        ))
        return result
    except (TypeError, ValueError) as e:
        result.errors.append(AlertParseIssue("JSON", f"не удалось прочитать: {e}"))
        return result

    if isinstance(data, dict):
        if "alerts" in data:
            extra = sorted(set(data) - {"alerts"})
            if extra:
                result.errors.append(AlertParseIssue(
                    "JSON", f"лишние поля верхнего уровня: {', '.join(extra)}",
                ))
                return result
            raw_items = data["alerts"]
            if not isinstance(raw_items, list):
                result.errors.append(AlertParseIssue("JSON", "поле alerts должно быть массивом"))
                return result
        else:
            raw_items = [data]
    elif isinstance(data, list):
        raw_items = data
    else:
        result.errors.append(AlertParseIssue(
            "JSON", "ожидался объект алерта, массив или {\"alerts\": [...]}",
        ))
        return result

    if not raw_items:
        result.errors.append(AlertParseIssue("JSON", "нет ни одного алерта"))
        return result
    if len(raw_items) > MAX_IMPORT_ALERTS:
        result.errors.append(AlertParseIssue(
            "JSON",
            f"слишком много алертов: {len(raw_items)} (максимум {MAX_IMPORT_ALERTS} за один раз)",
        ))
        return result

    for idx, item in enumerate(raw_items, start=1):
        location = f"Алерт {idx}"
        if not isinstance(item, dict):
            result.errors.append(AlertParseIssue(location, "ожидался объект {...}"))
            continue
        unknown = sorted(set(item) - _ALLOWED_FIELDS)
        if unknown:
            result.errors.append(AlertParseIssue(
                location, f"неизвестные поля: {', '.join(map(str, unknown))}",
            ))
            continue
        alert, issues = _build_alert(item, location)
        if alert is not None:
            result.valid.append(alert)
        result.errors.extend(issues)
    return result


# ==================== ВАЛИДАЦИЯ ПОЛЕЙ ====================

def _to_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name}: ожидалось положительное число")
    if isinstance(value, str):
        raw = value.strip().replace(",", ".")
        try:
            number = float(raw)
        except ValueError as e:
            raise ValueError(f"{field_name}: ожидалось положительное число") from e
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise ValueError(f"{field_name}: ожидалось положительное число")
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{field_name}: ожидалось положительное число")
    return number


def _parse_zone(value: Any) -> tuple[float, float]:
    """Зона: строка '64000-65000' или [64000, 65000]; low строго меньше high."""
    if isinstance(value, str):
        parts = _ZONE_SEP_RE.split(value.strip())
        if len(parts) != 2:
            raise ValueError("zone: ожидался диапазон LOW-HIGH, например 64000-65000")
        raw_low, raw_high = parts[0], parts[1]
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        raw_low, raw_high = value[0], value[1]
    else:
        raise ValueError("zone: ожидался диапазон LOW-HIGH, например 64000-65000")
    low = _to_positive_float(raw_low, "zone")
    high = _to_positive_float(raw_high, "zone")
    if low >= high:
        raise ValueError("zone: нижняя граница должна быть меньше верхней")
    return low, high


def _build_alert(
    fields: dict[str, Any],
    location: str,
) -> tuple[StructuredAlert | None, list[AlertParseIssue]]:
    issues: list[AlertParseIssue] = []

    def add(field_name: str, message: str) -> None:
        issues.append(AlertParseIssue(location, f"{field_name}: {message}"))

    symbol_raw = fields.get("symbol")
    symbol = normalize_symbol(symbol_raw) if isinstance(symbol_raw, str) else None
    if symbol is None:
        add("symbol", "поддерживаются только USDT-пары (например, BTCUSDT)")

    direction_raw = fields.get("direction")
    direction = normalize_direction(direction_raw) if isinstance(direction_raw, str) else None
    if direction is None:
        add("direction", "допустимо up, down или any")

    has_price = fields.get("price") not in (None, "")
    has_zone = fields.get("zone") not in (None, "")
    has_bounds = any(fields.get(k) not in (None, "") for k in ("price_low", "price_high"))
    if has_zone and has_bounds:
        add("zone", "укажите zone или price_low+price_high, но не одновременно")

    price: float | None = None
    low: float | None = None
    high: float | None = None
    if (has_price and (has_zone or has_bounds)):
        add("price", "укажите либо price, либо zone/price_low+price_high")
    elif has_price:
        try:
            price = _to_positive_float(fields["price"], "price")
        except ValueError as e:
            add("price", str(e).split(": ", 1)[-1])
    elif has_zone:
        try:
            low, high = _parse_zone(fields["zone"])
            price = (low + high) / 2
        except ValueError as e:
            add("zone", str(e).split(": ", 1)[-1])
    elif has_bounds and not (has_zone and has_bounds):
        if fields.get("price_low") in (None, "") or fields.get("price_high") in (None, ""):
            add("zone", "нужны обе границы: price_low и price_high")
        else:
            try:
                low = _to_positive_float(fields["price_low"], "price_low")
                high = _to_positive_float(fields["price_high"], "price_high")
                if low >= high:
                    raise ValueError("нижняя граница должна быть меньше верхней")
                price = (low + high) / 2
            except ValueError as e:
                add("zone", str(e).split(": ", 1)[-1])
                low = high = price = None
    elif not has_zone and not has_bounds:
        add("price", "укажите price или zone (LOW-HIGH)")

    scenario_raw = fields.get("scenario")
    scenario = ""
    if not isinstance(scenario_raw, str) or not scenario_raw.strip():
        add("scenario", "обязательное поле — краткое описание ожидаемого сценария")
    else:
        scenario = scenario_raw.strip()
        if len(scenario) > MAX_SCENARIO_LENGTH:
            add("scenario", f"максимум {MAX_SCENARIO_LENGTH} символов (сейчас {len(scenario)})")

    note_raw = fields.get("note", "")
    note = ""
    if note_raw is None:
        note = ""
    elif not isinstance(note_raw, str):
        add("note", "ожидалась строка")
    else:
        note = note_raw.strip()
        if len(note) > MAX_NOTE_LENGTH:
            add("note", f"максимум {MAX_NOTE_LENGTH} символов (сейчас {len(note)})")

    category_raw = fields.get("category", "linear")
    category = "linear"
    if category_raw is None or category_raw == "":
        category_raw = "linear"
    if not isinstance(category_raw, str):
        add("category", "допустимо linear или spot")
    else:
        category = category_raw.strip().lower()
        if category not in ("linear", "spot"):
            add("category", "допустимо linear или spot")

    if issues or symbol is None or direction is None or price is None:
        return None, issues
    return StructuredAlert(
        symbol=symbol,
        price=price,
        direction=direction,
        scenario=scenario,
        setup_note=note,
        category=category,
        price_low=low,
        price_high=high,
    ), []