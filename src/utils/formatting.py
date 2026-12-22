"""
Хелперы форматирования текста.

- html_escape — единый источник правды для экранирования &<> в Telegram HTML.
- truncate_text — короткие превью длинных описаний в списке алертов.
- format_created_at — время добавления алерта в UTC и возраст «N ч назад».
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime


def html_escape(text: str) -> str:
    """
    Экранирует &<> для безопасной вставки в Telegram HTML.

    ВАЖНО: & экранируется ПЕРВЫМ, иначе получится &amp;lt;
    вместо &lt; для '<'.

    Пустая строка или None → "".
    """
    if not text:
        return ""
    return (
        text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
    )


def truncate_text(text: str, limit: int) -> str:
    """Обрезает текст до limit символов, добавляя «…» вместо хвоста."""
    if not text or limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _format_age(seconds: float) -> str:
    """Человекочитаемый возраст: только что / N мин / N ч / N дн. назад."""
    if seconds < 60:
        return "только что"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = int(seconds // 3600)
    if hours < 24:
        return f"{hours} ч назад"
    days = int(seconds // 86400)
    return f"{days} дн. назад"


def format_created_at(
    created_at: float | int | None,
    *,
    now: float | None = None,
    with_age: bool = True,
) -> str:
    """Форматирует время добавления алерта: «22.12.2026 09:45 UTC (2 ч назад)».

    Время всегда в UTC, чтобы не зависеть от часового пояса машины, на
    которой запущен бот. Для отсутствующего/битого значения — «неизвестно».
    """
    try:
        ts = float(created_at) if created_at is not None else 0.0
    except (TypeError, ValueError):
        return "неизвестно"
    if not math.isfinite(ts) or ts <= 0:
        return "неизвестно"
    try:
        dt = datetime.fromtimestamp(ts, UTC)
    except (OverflowError, OSError, ValueError):
        return "неизвестно"
    text = dt.strftime("%d.%m.%Y %H:%M UTC")
    if with_age:
        ref = time.time() if now is None else float(now)
        text += f" ({_format_age(max(0.0, ref - ts))})"
    return text