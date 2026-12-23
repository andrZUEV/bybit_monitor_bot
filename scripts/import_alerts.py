#!/usr/bin/env python
"""
Прямая загрузка сложных алертов в состояние работающего бота (на сервере).

Запускается на машине, где лежит production-репозиторий и его .venv:

    .venv/bin/python scripts/import_alerts.py --file /path/alerts.md
    .venv/bin/python scripts/import_alerts.py --file /path/alerts.md --apply

Без --apply только проверяет файл. С --apply:
  1. файл проверяется целиком; при любой ошибке не меняется ничего;
  2. сервис systemd останавливается на время записи (чтобы не было гонки
     с monitor thread, который тоже сохраняет alerts.json);
  3. data/alerts.json резервируется в data/backups/alerts-*.json;
  4. алерты добавляются/обновляются через AlertsManager (те же правила
     дедупликации и created_at, что у Telegram-импорта);
  5. при исключении файл алертов восстанавливается из резервной копии;
  6. сервис запускается обратно и проверяется, что он active.

Для обычной загрузки с локального компьютера используйте scripts/upload_alerts.py:
он сам доставит файл по SSH и вызовет этот скрипт.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.alerts import AlertsManager  # noqa: E402
from src.parsers.structured_alerts import parse_structured_file  # noqa: E402

DEFAULT_STORAGE = ROOT / "data" / "alerts.json"
DEFAULT_SERVICE = "bybit-monitor-bot.service"


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", *args], capture_output=True, text=True, check=False,
    )


def service_state(service: str) -> str:
    """Состояние systemd-юнита: active / inactive / failed / unavailable."""
    try:
        result = _systemctl("is-active", service)
    except OSError:
        return "unavailable"
    state = result.stdout.strip()
    return state or "unknown"


def _backup_storage(storage: Path) -> Path | None:
    """Копия alerts.json перед импортом: data/backups/alerts-ГГГГММДД-ЧЧММСС.json."""
    if not storage.exists():
        return None
    backup_dir = storage.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"alerts-{stamp}.json"
    counter = 1
    while backup.exists():
        backup = backup_dir / f"alerts-{stamp}-{counter}.json"
        counter += 1
    shutil.copy2(storage, backup)
    try:
        os.chmod(backup, 0o600)
    except OSError:
        pass
    return backup


def import_alerts_file(
    file_path: str | Path,
    storage_path: str | Path = DEFAULT_STORAGE,
    *,
    service: str | None = DEFAULT_SERVICE,
    apply: bool = False,
) -> tuple[dict[str, Any], int]:
    """Проверяет файл и (при apply=True) загружает алерты в storage_path.

    Возвращает (отчёт-словарь, код выхода): 0 — успех, 1 — ошибка применения,
    2 — файл не прошёл проверку (ничего не изменено).
    """
    path = Path(file_path)
    storage = Path(storage_path)
    report: dict[str, Any] = {
        "ok": False,
        "applied": False,
        "file": str(path),
        "storage": str(storage),
        "total_valid": 0,
        "planned": 0,
        "added": 0,
        "updated": 0,
        "rejected": 0,
        "rolled_back": False,
        "backup": None,
        "errors": [],
        "items": [],
        "service": {
            "name": service,
            "state_before": None,
            "state_after": None,
        },
    }

    try:
        content = path.read_bytes()
    except OSError as e:
        report["errors"].append({"location": "Файл", "message": f"не удалось прочитать: {e}"})
        return report, 1

    result = parse_structured_file(path.name, content)
    report["total_valid"] = len(result.valid)
    report["rejected"] = len({issue.location for issue in result.errors})
    report["errors"] = [
        {"location": issue.location, "message": issue.message}
        for issue in result.errors
    ]
    if result.errors or not result.valid:
        if not report["errors"]:
            report["errors"].append({"location": "Файл", "message": "нет валидных алертов"})
        return report, 2

    if not apply:
        report["ok"] = True
        report["planned"] = len(result.valid)
        return report, 0

    was_active = bool(service) and service_state(service) == "active"
    if service:
        report["service"]["state_before"] = service_state(service)
    if was_active:
        stop = _systemctl("stop", service)
        if stop.returncode != 0:
            detail = (stop.stderr or stop.stdout).strip()[:300]
            report["errors"].append({
                "location": "Сервис",
                "message": f"не удалось остановить {service}: {detail or stop.returncode}",
            })
            report["service"]["state_after"] = service_state(service)
            return report, 1

    backup: Path | None = None
    code = 0
    items: list[dict[str, Any]] = []
    try:
        backup = _backup_storage(storage)
        report["backup"] = str(backup) if backup else None
        manager = AlertsManager(str(storage))
        added = 0
        updated = 0
        for alert in result.valid:
            success, replaced = manager.add_alert(
                alert.symbol, alert.price, alert.direction, alert.category,
                alert.setup_note,
                price_low=alert.price_low, price_high=alert.price_high,
                scenario=alert.scenario,
            )
            if not success:
                raise RuntimeError(
                    f"AlertsManager не сохранил {alert.symbol} {alert.direction} {alert.price}"
                )
            action = "updated" if replaced else "added"
            if replaced:
                updated += 1
            else:
                added += 1
            items.append({
                "symbol": alert.symbol,
                "direction": alert.direction,
                "price": alert.price,
                "action": action,
            })
        report["added"] = added
        report["updated"] = updated
        report["items"] = items
        report["applied"] = True
        report["ok"] = True
    except Exception as e:  # noqa: BLE001 — отчёт должен вернуться, сервис подняться
        code = 1
        report["ok"] = False
        report["applied"] = False
        report["added"] = 0
        report["updated"] = 0
        report["items"] = []
        report["errors"].append({
            "location": "Импорт",
            "message": f"{type(e).__name__}: {e}",
        })
        if backup is not None and backup.exists():
            try:
                shutil.copy2(backup, storage)
                report["rolled_back"] = True
            except OSError as restore_error:
                report["errors"].append({
                    "location": "Откат",
                    "message": f"не удалось восстановить {backup}: {restore_error}",
                })
    finally:
        if was_active:
            start = _systemctl("start", service)
            if start.returncode == 0:
                for _ in range(20):
                    state = service_state(service)
                    if state == "active":
                        break
                    time.sleep(0.25)
                report["service"]["state_after"] = service_state(service)
                if report["service"]["state_after"] != "active":
                    report["ok"] = False
                    report["errors"].append({
                        "location": "Сервис",
                        "message": (
                            "после импорта сервис не active: "
                            f"{report['service']['state_after']}"
                        ),
                    })
                    if code == 0:
                        code = 1
            else:
                detail = (start.stderr or start.stdout).strip()[:300]
                report["ok"] = False
                report["errors"].append({
                    "location": "Сервис",
                    "message": f"не удалось запустить {service}: {detail or start.returncode}",
                })
                report["service"]["state_after"] = service_state(service)
                if code == 0:
                    code = 1
        elif service:
            report["service"]["state_after"] = service_state(service)
    return report, code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Прямая загрузка алертов (.md/.txt/.json) в alerts.json бота",
    )
    parser.add_argument("--file", required=True, help="файл с алертами")
    parser.add_argument(
        "--storage", default=str(DEFAULT_STORAGE),
        help="путь к alerts.json (по умолчанию data/alerts.json проекта)",
    )
    parser.add_argument(
        "--service", default=DEFAULT_SERVICE,
        help="systemd-юнит; пустая строка — не управлять сервисом",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="реально применить изменения (без флага — только проверка)",
    )
    args = parser.parse_args(argv)
    service = args.service.strip() or None
    report, code = import_alerts_file(
        args.file, args.storage, service=service, apply=args.apply,
    )
    print(json.dumps(report, ensure_ascii=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())