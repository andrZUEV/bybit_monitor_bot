"""
Модуль управления алертами с поддержкой времени создания и потокобезопасности
"""

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Максимальная длина заметки к алерту: защита alerts.json от раздувания
# и от вставки мегабайтного текста через Telegram.
MAX_NOTE_LENGTH = 500
# Максимальная длина краткого сценария в структурированном алерте.
# Сценарий показывается в списке и в сработавшем уведомлении, поэтому он короткий.
MAX_SCENARIO_LENGTH = 300


@dataclass
class AlertRule:
    """Правило алерта: точка (`price`) или зона (`price_low`/`price_high`).

    Этап 10: зона — это диапазон, внутри которого цена считается «на уровне».
    Старые записи без границ читаются как точечные (`is_zone == False`),
    поэтому миграция файла `alerts.json` не нужна.
    """
    price: float
    direction: str  # 'up', 'down', 'any'
    setup_note: str = ""
    created_at: float = field(default_factory=time.time)
    # Нижняя/верхняя границы зоны. None/None — точечный алерт.
    price_low: float | None = None
    price_high: float | None = None
    # Краткое описание ожидаемого сценария (для сложных алертов).
    # Пустая строка у старых быстрых алертов — обратная совместимость.
    scenario: str = ""

    # ---------- Зона ----------

    @property
    def is_zone(self) -> bool:
        return (
            self.price_low is not None
            and self.price_high is not None
            and self.price_high > self.price_low
        )

    @property
    def low(self) -> float:
        """Нижняя граница: у точки совпадает с ценой."""
        return float(self.price_low) if self.is_zone else float(self.price)

    @property
    def high(self) -> float:
        """Верхняя граница: у точки совпадает с ценой."""
        return float(self.price_high) if self.is_zone else float(self.price)

    def zone_label(self, fmt: str = ",.4f") -> str:
        """Подпись для сообщений: '66,000.0000–66,500.0000' или '66,000.0000'."""
        if self.is_zone:
            return f"{self.low:{fmt}}–{self.high:{fmt}}"
        return f"{self.price:{fmt}}"

    def overlaps(self, other: "AlertRule") -> bool:
        """Пересекаются ли диапазоны при одинаковом направлении (дедуп)."""
        if self.direction != other.direction:
            return False
        return self.low <= other.high and other.low <= self.high

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Optional['AlertRule']:
        """Безопасное создание из словаря с игнорированием битых записей.

        Миграция Этапа 10: файл без `price_low`/`price_high` даёт точечный
        алерт; вывернутая зона (`high < low`) разворачивается; одиночная
        граница игнорируется — лучше точка, чем полузона.
        """
        try:
            # Если data - это строка (например, случайно записалось "up" вместо dict), игнорируем
            if isinstance(data, str):
                return None
            
            price = float(data.get('price', 0))
            direction = str(data.get('direction', 'any'))
            setup_note = str(data.get('setup_note', '') or '')
            scenario = str(data.get('scenario', '') or '')
            # Старые записи без времени считаем «время неизвестно» (0), а не «только что».
            created_at = float(data.get('created_at') or 0.0)

            price_low, price_high = cls._read_bounds(data)
            if price_low is not None and price_high is not None and price <= 0:
                # Старая запись могла потерять price — центр зоны его заменит.
                price = (price_low + price_high) / 2

            return cls(
                price=price,
                direction=direction,
                setup_note=setup_note,
                created_at=created_at,
                price_low=price_low,
                price_high=price_high,
                scenario=scenario,
            )
        except (ValueError, TypeError, AttributeError) as e:
            logger.warning(f"⚠️ Пропущен некорректный алерт: {data}. Ошибка: {e}")
            return None

    @staticmethod
    def _read_bounds(data: dict[str, Any]) -> tuple[float | None, float | None]:
        """Читает границы зоны, нормализуя порядок и отбрасывая полузоны."""
        raw_low = data.get('price_low')
        raw_high = data.get('price_high')
        try:
            low = float(raw_low) if raw_low not in (None, "") else None
            high = float(raw_high) if raw_high not in (None, "") else None
        except (TypeError, ValueError):
            return None, None

        if low is None or high is None:
            return None, None
        if high < low:
            low, high = high, low
        if high == low:
            return None, None
        if low <= 0:
            return None, None
        return low, high

    def __eq__(self, other):
        if not isinstance(other, AlertRule):
            return False
        return self.price == other.price and self.direction == other.direction


@dataclass
class Asset:
    """Актив с набором правил алертов"""
    symbol: str
    category: str
    alerts: list[AlertRule]
    
    def to_dict(self) -> dict[str, Any]:
        return {
            'symbol': self.symbol,
            'category': self.category,
            'alerts': [a.to_dict() for a in self.alerts]
        }
    
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'Asset':
        """Безопасное создание актива с фильтрацией битых алертов"""
        alerts = []
        raw_alerts = data.get('alerts', [])
        
        if isinstance(raw_alerts, list):
            for a in raw_alerts:
                rule = AlertRule.from_dict(a)
                if rule:  # Добавляем только валидные правила
                    alerts.append(rule)
        
        return cls(
            symbol=str(data.get('symbol', 'UNKNOWN')),
            category=str(data.get('category', 'linear')),
            alerts=alerts
        )


class AlertsManager:
    """
    Потокобезопасный менеджер алертов.
    Все операции чтения/записи защищены threading.Lock.
    """
    
    _global_lock = threading.RLock()
    
    def __init__(self, storage_path: str = "data/alerts.json"):
        self.storage_path = Path(storage_path)
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.assets: list[Asset] = []
        self._lock = threading.RLock()
        self.load()
    
    @staticmethod
    def _read_assets(path: Path) -> list[Asset] | None:
        """
        Читает файл алертов и возвращает список Asset.

        None — файл отсутствует/битый/не того формата. Вызывающий решает,
        что делать: восстановить из .bak или оставить текущее состояние.
        """
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            assets: list[Asset] = []
            for a in data.get("assets", []):
                if isinstance(a, dict):
                    asset = Asset.from_dict(a)
                    if asset.symbol != "UNKNOWN" or asset.alerts:
                        assets.append(asset)
            return assets
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            return None

    def load(self):
        """
        Загружает алерты из файла (потокобезопасно).

        При ошибке чтения НЕ обнуляет текущее состояние: сначала пробует
        .bak, иначе оставляет то, что уже в памяти. Иначе транзиентная
        ошибка I/O + следующее сохранение затирали бы все алерты.
        """
        with self._lock:
            assets = self._read_assets(self.storage_path)
            if assets is not None:
                self.assets = assets
                return

            if not self.storage_path.exists():
                # Файла нет (первый запуск или его удалили) — не трогаем
                # память: при старте она и так пустая.
                return

            logger.error(
                "⚠️ Не удалось прочитать alerts.json — пробую .bak"
            )
            backup_path = self.storage_path.with_suffix(".json.bak")
            backup = self._read_assets(backup_path)
            if backup is not None:
                self.assets = backup
                logger.warning(
                    f"✅ Восстановлено из .bak: {len(self.assets)} активов"
                )
                return

            logger.error(
                "❌ .bak тоже недоступен — оставляю алерты в памяти как есть"
            )

    def save(self) -> None:
        """Атомарная запись через mkstemp + os.replace.

        Весь блок под self._lock — иначе при параллельных add_alert
        два потока одновременно зовут os.replace на одном dst, и на
        Windows это даёт WinError 5.

        .bak обновляется КОПИЕЙ только если текущий файл валиден: битый
        файл не должен вытеснять последнюю хорошую копию.
        """
        with self._lock:
            path = Path(self.storage_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"assets": [a.to_dict() for a in self.assets]}
            fd, tmp_name = tempfile.mkstemp(
                prefix=path.name + ".", suffix=".tmp", dir=str(path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                if path.exists() and self._read_assets(path) is not None:
                    backup_path = path.with_suffix(".json.bak")
                    try:
                        shutil.copy2(path, backup_path)
                    except OSError as e:
                        logger.warning(f"⚠️ Не удалось обновить .bak: {e}")
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
    
    def get_all_alerts(self) -> list[Asset]:
        """Возвращает копию списка активов (потокобезопасно)"""
        with self._lock:
            return list(self.assets)
    
    def add_alert(
        self,
        symbol: str,
        price: float,
        direction: str,
        category: str = "linear",
        setup_note: str = "",
        price_low: float | None = None,
        price_high: float | None = None,
        scenario: str = "",
    ) -> tuple:

        """Добавляет алерт (точку или зону). Возвращает (success, replaced).

        Дедуп с Этапа 10: заменяем алерт, если у того же символа и **того же
        направления** диапазоны пересекаются. Раньше сравнивалась только цена
        и игнорировалось направление — «down» затирал «up» на той же цене.
        """
        symbol = symbol.upper()
        if direction not in ['up', 'down', 'any']:
            return False, False

        center, low, high = self._normalize_zone(price, price_low, price_high)
        if center <= 0:
            return False, False

        new_rule = AlertRule(
            price=center,
            direction=direction,
            setup_note=(setup_note or "").strip()[:MAX_NOTE_LENGTH],
            price_low=low,
            price_high=high,
            scenario=(scenario or "").strip()[:MAX_SCENARIO_LENGTH],
        )

        with self._lock:
            for asset in self.assets:
                if asset.symbol == symbol:
                    existing_idx = None
                    for i, rule in enumerate(asset.alerts):
                        if rule.overlaps(new_rule):
                            existing_idx = i
                            break
                    
                    if existing_idx is not None:
                        old_rule = asset.alerts[existing_idx]
                        new_rule.created_at = old_rule.created_at  # Сохраняем время создания
                        asset.alerts[existing_idx] = new_rule
                        self.save()
                        return True, True
                    
                    asset.alerts.append(new_rule)
                    self.save()
                    return True, False
            
            new_asset = Asset(symbol=symbol, category=category, alerts=[new_rule])
            self.assets.append(new_asset)
        
        self.save()
        return True, False

    @staticmethod
    def _normalize_zone(
        price: float,
        price_low: float | None,
        price_high: float | None,
    ) -> tuple[float, float | None, float | None]:
        """Приводит границы зоны в порядок. Полузона превращается в точку."""
        try:
            center = float(price)
        except (TypeError, ValueError):
            center = 0.0

        if price_low is None or price_high is None:
            return center, None, None
        try:
            low = float(price_low)
            high = float(price_high)
        except (TypeError, ValueError):
            return center, None, None

        if high < low:
            low, high = high, low
        if high <= 0 or low <= 0:
            return center, None, None
        if high == low:
            return low, None, None
        if center <= 0:
            center = (low + high) / 2
        return center, low, high
    
    def remove_alert(self, symbol: str, price: float, direction: str) -> bool:
        """Удаляет конкретный алерт"""
        symbol = symbol.upper()
        with self._lock:
            for asset in self.assets:
                if asset.symbol == symbol:
                    initial_len = len(asset.alerts)
                    asset.alerts = [
                        a for a in asset.alerts 
                        if not (a.price == float(price) and a.direction == direction)
                    ]
                    if len(asset.alerts) < initial_len:
                        if not asset.alerts:
                            self.assets.remove(asset)
                        self.save()
                        return True
        return False
    
    def remove_all_alerts_for_symbol(self, symbol: str) -> bool:
        """Удаляет все алерты для символа"""
        symbol = symbol.upper()
        with self._lock:
            initial_len = len(self.assets)
            self.assets = [a for a in self.assets if a.symbol != symbol]
            removed = len(self.assets) < initial_len
        
        if removed:
            self.save()
        return removed
    
    def clear_all(self):
        """Очищает все алерты"""
        with self._lock:
            self.assets = []
        self.save()