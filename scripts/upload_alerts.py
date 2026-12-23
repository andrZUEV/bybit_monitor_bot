#!/usr/bin/env python
"""
Загрузка алертов с локального компьютера прямо в бота на сервере по SSH.

Пример:
    python scripts/upload_alerts.py --host 203.0.113.10 --key ~/.ssh/id_ed25519 \\
        --apply C:/alerts/BTC_ETH_SOL.md

Без --apply только проверяет файл локально и ничего не отправляет.
С --apply:
  1. локально проверяет файл тем же парсером, что и бот (ошибка = ничего не отправлено);
  2. копирует файл во временный путь на сервере через scp;
  3. запускает scripts/import_alerts.py на сервере: он останавливает сервис,
     делает резервную копию alerts.json, загружает алерты и запускает сервис;
  4. удаляет временный файл и печатает итог.

Ключ и known_hosts не печатаются. Пароль SSH не используется (BatchMode).
Параметры можно задать переменными окружения: BYBIT_DEPLOY_HOST,
BYBIT_DEPLOY_USER, BYBIT_DEPLOY_PORT, BYBIT_SSH_KEY, BYBIT_SSH_KNOWN_HOSTS,
BYBIT_REMOTE_DIR, BYBIT_SERVICE.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.parsers.structured_alerts import parse_structured_file  # noqa: E402

DEFAULT_REMOTE_DIR = "/opt/bybit-monitor-bot"
DEFAULT_SERVICE = "bybit-monitor-bot.service"
DEFAULT_REMOTE_PYTHON = ".venv/bin/python"

Runner = Callable[..., subprocess.CompletedProcess]


def _text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _error_report(file_path: str, location: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "applied": False,
        "file": file_path,
        "errors": [{"location": location, "message": message}],
    }


def upload_alerts(
    file_path: str | Path,
    *,
    host: str | None,
    key: str | Path,
    user: str = "root",
    port: int = 22,
    known_hosts: str | Path | None = None,
    remote_dir: str = DEFAULT_REMOTE_DIR,
    service: str = DEFAULT_SERVICE,
    remote_python: str = DEFAULT_REMOTE_PYTHON,
    apply: bool = False,
    runner: Runner = subprocess.run,
) -> tuple[dict[str, Any], int]:
    """Проверяет файл и при apply=True прогоняет его через серверный импорт."""
    path = Path(file_path)
    try:
        content = path.read_bytes()
    except OSError as e:
        return _error_report(str(path), "Файл", f"не удалось прочитать: {e}"), 1

    parsed = parse_structured_file(path.name, content)
    if parsed.errors or not parsed.valid:
        errors = [
            {"location": issue.location, "message": issue.message}
            for issue in parsed.errors
        ]
        if not errors:
            errors = [{"location": "Файл", "message": "нет валидных алертов"}]
        return {
            "ok": False,
            "applied": False,
            "file": str(path),
            "total_valid": len(parsed.valid),
            "rejected": len({e["location"] for e in errors}),
            "errors": errors,
        }, 2

    if not apply:
        return {
            "ok": True,
            "applied": False,
            "file": str(path),
            "total_valid": len(parsed.valid),
            "planned": len(parsed.valid),
            "errors": [],
        }, 0

    if not host:
        return _error_report(str(path), "Параметры", "не задан --host (или BYBIT_DEPLOY_HOST)"), 1
    key_path = Path(key).expanduser()
    if not key_path.is_file():
        return _error_report(str(path), "SSH-ключ", "файл ключа не найден"), 1
    if known_hosts is None:
        sibling = key_path.with_name("known_hosts")
        known_hosts = sibling if sibling.exists() else Path.home() / ".ssh" / "known_hosts"
    kh_path = Path(known_hosts).expanduser()
    if not kh_path.is_file():
        return _error_report(str(path), "SSH", "файл known_hosts не найден"), 1

    ssh_bin = shutil.which("ssh")
    scp_bin = shutil.which("scp")
    if not ssh_bin or not scp_bin:
        return _error_report(str(path), "SSH", "не найдены ssh/scp в PATH"), 1

    common = [
        "-i", str(key_path),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={kh_path}",
        "-o", "UpdateHostKeys=no",
    ]
    target = f"{user}@{host}"
    remote_tmp = f"/tmp/bybit_alert_upload_{uuid.uuid4().hex}{path.suffix.lower()}"

    scp_cmd = [
        scp_bin, "-q", *common[:2], "-P", str(port), *common[2:],
        str(path), f"{target}:{remote_tmp}",
    ]
    try:
        copied = runner(scp_cmd, capture_output=True, check=False)
    except OSError as e:
        return _error_report(str(path), "SCP", f"не удалось запустить scp: {e}"), 1
    if copied.returncode != 0:
        detail = (_text(copied.stderr) or _text(copied.stdout)).strip()[:400]
        return _error_report(str(path), "SCP", detail or f"scp exit {copied.returncode}"), 1

    remote_args = [
        remote_python, "scripts/import_alerts.py",
        "--file", remote_tmp,
        "--storage", "data/alerts.json",
        "--service", service,
    ]
    if apply:
        remote_args.append("--apply")
    remote_cmd = (
        f"cd {shlex.quote(remote_dir)} && "
        + " ".join(shlex.quote(arg) for arg in remote_args)
    )
    ssh_cmd = [ssh_bin, *common[:2], "-p", str(port), *common[2:], target, remote_cmd]
    try:
        try:
            completed = runner(ssh_cmd, capture_output=True, check=False)
        except OSError as e:
            return _error_report(str(path), "SSH", f"не удалось запустить ssh: {e}"), 1
        stdout = _text(completed.stdout).strip()
        report: dict[str, Any]
        try:
            report = json.loads(stdout.splitlines()[-1]) if stdout else {}
        except (ValueError, TypeError):
            report = {}
        if not isinstance(report, dict) or "ok" not in report:
            detail = (_text(completed.stderr) or stdout).strip()[:400]
            report = _error_report(
                str(path), "Импорт на сервере", detail or f"ssh exit {completed.returncode}",
            )
            return report, 1
        return report, int(completed.returncode)
    finally:
        # Временный файл на сервере удаляем всегда, даже при ошибке импорта.
        cleanup_cmd = [
            ssh_bin, *common[:2], "-p", str(port), *common[2:], target,
            f"rm -f -- {shlex.quote(remote_tmp)}",
        ]
        try:
            runner(cleanup_cmd, capture_output=True, check=False)
        except OSError:
            pass


def print_report(report: dict[str, Any]) -> None:
    """Короткий человекочитаемый итог (без секретов и без полного содержимого алертов)."""
    errors = report.get("errors") or []
    if report.get("ok") and not report.get("applied"):
        print(
            f"Проверка пройдена: карточек {report.get('total_valid', report.get('planned', 0))}, "
            "ошибок нет. Для загрузки в бота добавьте --apply."
        )
    elif report.get("ok") and report.get("applied"):
        service = report.get("service") or {}
        print(
            "Загрузка в бота выполнена: "
            f"добавлено {report.get('added', 0)}, обновлено {report.get('updated', 0)}, "
            f"всего карточек {report.get('total_valid', 0)}."
        )
        if service.get("name"):
            print(f"Сервис {service['name']}: {service.get('state_after')}")
        if report.get("backup"):
            print(f"Резервная копия alerts.json: {report['backup']}")
    else:
        print("Загрузка НЕ выполнена — изменения не применены.")
        if report.get("total_valid"):
            print(f"Валидных карточек: {report.get('total_valid')}")
    for issue in errors[:15]:
        print(f"• {issue.get('location', '')}: {issue.get('message', '')}")
    if len(errors) > 15:
        print(f"… и ещё {len(errors) - 15} ошибок")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Загрузить алерты (.md/.txt/.json) прямо в бота по SSH",
    )
    parser.add_argument("file", help="локальный файл с алертами")
    parser.add_argument("--host", default=os.getenv("BYBIT_DEPLOY_HOST"), help="SSH-хост сервера")
    parser.add_argument("--user", default=os.getenv("BYBIT_DEPLOY_USER", "root"))
    parser.add_argument("--port", type=int, default=int(os.getenv("BYBIT_DEPLOY_PORT", "22")))
    parser.add_argument(
        "--key", default=os.getenv("BYBIT_SSH_KEY") or str(Path.home() / ".ssh" / "id_ed25519"),
        help="приватный SSH-ключ (содержимое не печатается)",
    )
    parser.add_argument("--known-hosts", default=os.getenv("BYBIT_SSH_KNOWN_HOSTS"))
    parser.add_argument("--remote-dir", default=os.getenv("BYBIT_REMOTE_DIR", DEFAULT_REMOTE_DIR))
    parser.add_argument("--service", default=os.getenv("BYBIT_SERVICE", DEFAULT_SERVICE))
    parser.add_argument(
        "--remote-python", default=os.getenv("BYBIT_REMOTE_PYTHON", DEFAULT_REMOTE_PYTHON),
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="реально загрузить в бота (без флага — только проверка)",
    )
    args = parser.parse_args(argv)
    report, code = upload_alerts(
        args.file,
        host=args.host,
        user=args.user,
        port=args.port,
        key=args.key,
        known_hosts=args.known_hosts,
        remote_dir=args.remote_dir,
        service=args.service,
        remote_python=args.remote_python,
        apply=args.apply,
    )
    print_report(report)
    return code


if __name__ == "__main__":
    raise SystemExit(main())