"""Тесты прямой загрузки алертов: scripts/import_alerts.py и scripts/upload_alerts.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import import_alerts as ia  # noqa: E402
import upload_alerts as ua  # noqa: E402

from src.core.alerts import AlertsManager  # noqa: E402


def _card(
    symbol: str = "BTCUSDT",
    direction: str = "up",
    price: str = "65000",
    scenario: str = "Пробой сопротивления после ретеста",
    note: str = "4H, объём выше среднего",
) -> str:
    return (
        "=== ALERT ===\n"
        f"symbol: {symbol}\n"
        f"direction: {direction}\n"
        f"price: {price}\n"
        f"scenario: {scenario}\n"
        f"note: {note}\n"
    )


class TestServerImportValidation:
    def test_dry_run_valid_does_not_create_storage(self, tmp_path):
        src = tmp_path / "alerts.md"
        src.write_text("# Заголовок\n\n" + _card(), encoding="utf-8")
        storage = tmp_path / "data" / "alerts.json"

        report, code = ia.import_alerts_file(src, storage, service=None, apply=False)

        assert code == 0 and report["ok"] is True
        assert report["applied"] is False
        assert report["planned"] == 1
        assert not storage.exists()
        assert not (tmp_path / "data" / "backups").exists()

    def test_invalid_file_rejected_without_touching_storage(self, tmp_path):
        storage = tmp_path / "alerts.json"
        mgr = AlertsManager(str(storage))
        mgr.add_alert("BTCUSDT", 65000.0, "up", setup_note="old", scenario="old")
        before = storage.read_bytes()
        src = tmp_path / "bad.md"
        src.write_text(
            _card("ETHUSDT", "down", "3200", "Отбой") + "\n"
            "=== ALERT ===\nsymbol: SOLUSDT\ndirection: up\nprice: 100\n",
            encoding="utf-8",
        )

        report, code = ia.import_alerts_file(src, storage, service=None, apply=True)

        assert code == 2 and report["ok"] is False and report["applied"] is False
        assert report["added"] == 0 and report["updated"] == 0
        assert report["total_valid"] == 1
        assert report["rejected"] == 1
        assert any("scenario" in e["message"] for e in report["errors"])
        assert storage.read_bytes() == before
        assert not (tmp_path / "backups").exists()


class TestServerImportApply:
    def test_apply_adds_and_updates_with_backup(self, tmp_path):
        storage = tmp_path / "data" / "alerts.json"
        mgr = AlertsManager(str(storage))
        mgr.add_alert("BTCUSDT", 65000.0, "up", setup_note="old", scenario="Старый сценарий")
        old_created = mgr.get_all_alerts()[0].alerts[0].created_at
        src = tmp_path / "alerts.txt"
        src.write_text(
            _card("BTCUSDT", "up", "65000", "Новый сценарий", "Новая заметка") + "\n"
            + _card("ETHUSDT", "down", "3200", "Отбой от сопротивления"),
            encoding="utf-8",
        )

        report, code = ia.import_alerts_file(src, storage, service=None, apply=True)

        assert code == 0 and report["ok"] is True and report["applied"] is True
        assert report["added"] == 1 and report["updated"] == 1
        assert Path(report["backup"]).is_file()
        reloaded = AlertsManager(str(storage))
        by_symbol = {a.symbol: a for a in reloaded.get_all_alerts()}
        btc = by_symbol["BTCUSDT"].alerts[0]
        eth = by_symbol["ETHUSDT"].alerts[0]
        assert eth.direction == "down"
        assert btc.scenario == "Новый сценарий"
        assert btc.setup_note == "Новая заметка"
        assert btc.created_at == old_created
        assert report["service"]["state_before"] is None
        assert report["service"]["state_after"] is None

    def test_zone_and_scenario_are_stored(self, tmp_path):
        storage = tmp_path / "alerts.json"
        src = tmp_path / "alerts.txt"
        src.write_text(
            "=== ALERT ===\nsymbol: sol\ndirection: down\nzone: 150-160\n"
            "scenario: Отбой от зоны сопротивления\ncategory: spot\n",
            encoding="utf-8",
        )

        report, code = ia.import_alerts_file(src, storage, service=None, apply=True)

        assert code == 0 and report["added"] == 1
        asset = AlertsManager(str(storage)).get_all_alerts()[0]
        rule = asset.alerts[0]
        assert asset.symbol == "SOLUSDT"
        assert asset.category == "spot"
        assert rule.is_zone and (rule.price_low, rule.price_high) == (150.0, 160.0)
        assert rule.scenario == "Отбой от зоны сопротивления"

    def test_exception_rolls_back_alerts_file(self, tmp_path, monkeypatch):
        storage = tmp_path / "data" / "alerts.json"
        mgr = AlertsManager(str(storage))
        mgr.add_alert("BTCUSDT", 65000.0, "up", setup_note="old", scenario="old")
        before = storage.read_bytes()
        src = tmp_path / "alerts.txt"
        src.write_text(
            _card("ETHUSDT", "down", "3200", "Первая") + "\n"
            + _card("SOLUSDT", "up", "150", "Вторая"),
            encoding="utf-8",
        )
        original = ia.AlertsManager.add_alert
        calls = {"n": 0}

        def flaky(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk full")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(ia.AlertsManager, "add_alert", flaky)

        report, code = ia.import_alerts_file(src, storage, service=None, apply=True)

        assert code == 1 and report["ok"] is False and report["applied"] is False
        assert report["rolled_back"] is True
        assert any("disk full" in e["message"] for e in report["errors"])
        assert storage.read_bytes() == before
        assert Path(report["backup"]).is_file()

    def test_service_is_stopped_before_import_and_started_after(self, tmp_path, monkeypatch):
        storage = tmp_path / "alerts.json"
        src = tmp_path / "alerts.txt"
        src.write_text(_card(), encoding="utf-8")
        events: list[str] = []
        real_add = ia.AlertsManager.add_alert

        def fake_systemctl(*args):
            events.append(args[0])
            if args[0] == "is-active":
                return SimpleNamespace(returncode=0, stdout="active\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def spy_add(self, *args, **kwargs):
            events.append("add_alert")
            return real_add(self, *args, **kwargs)

        monkeypatch.setattr(ia, "_systemctl", fake_systemctl)
        monkeypatch.setattr(ia.AlertsManager, "add_alert", spy_add)

        report, code = ia.import_alerts_file(
            src, storage, service="bybit-monitor-bot.service", apply=True,
        )

        assert code == 0 and report["ok"] is True
        assert report["service"]["state_before"] == "active"
        assert report["service"]["state_after"] == "active"
        assert events.index("stop") < events.index("add_alert") < events.index("start")


class TestUploaderLocalValidation:
    def test_dry_run_needs_no_host_or_runner(self, tmp_path):
        src = tmp_path / "alerts.md"
        src.write_text(_card(), encoding="utf-8")

        def runner(*args, **kwargs):  # pragma: no cover - не должен вызываться
            raise AssertionError("runner called on dry-run")

        report, code = ua.upload_alerts(
            src, host=None, key=tmp_path / "missing_key", apply=False, runner=runner,
        )

        assert code == 0 and report["ok"] is True and report["planned"] == 1
        assert report["applied"] is False

    def test_invalid_file_is_not_sent(self, tmp_path):
        src = tmp_path / "alerts.md"
        src.write_text("=== ALERT ===\nsymbol: BTCUSDT\n", encoding="utf-8")

        def runner(*args, **kwargs):  # pragma: no cover - не должен вызываться
            raise AssertionError("runner called for invalid file")

        report, code = ua.upload_alerts(
            src, host="example.test", key=tmp_path / "missing_key", apply=True, runner=runner,
        )

        assert code == 2 and report["ok"] is False and report["applied"] is False
        assert report["errors"]

    def test_apply_uploads_runs_remote_import_and_cleans_temp(self, tmp_path):
        src = tmp_path / "alerts.md"
        src.write_text(_card(), encoding="utf-8")
        key = tmp_path / "id_ed25519"
        key.write_text("dummy key content", encoding="utf-8")
        kh = tmp_path / "known_hosts"
        kh.write_text("dummy hosts", encoding="utf-8")
        calls: list[list[str]] = []
        remote_report = {
            "ok": True, "applied": True, "total_valid": 1, "added": 1, "updated": 0,
            "backup": "/opt/bybit-monitor-bot/data/backups/alerts-1.json",
            "service": {"name": "bybit-monitor-bot.service", "state_after": "active"},
            "errors": [],
        }

        def runner(cmd, **kwargs):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "import_alerts.py" in joined:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(json.dumps(remote_report, ensure_ascii=False) + "\n").encode("utf-8"),
                    stderr=b"",
                )
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        report, code = ua.upload_alerts(
            src, host="example.test", key=key, known_hosts=kh, apply=True, runner=runner,
        )

        assert code == 0 and report["added"] == 1 and report["applied"] is True
        assert len(calls) == 3
        scp_cmd, ssh_cmd, cleanup_cmd = calls
        assert Path(scp_cmd[0]).name.lower().startswith("scp")
        assert "-P" in scp_cmd and str(src) in scp_cmd
        assert "import_alerts.py" in ssh_cmd[-1]
        assert "--apply" in ssh_cmd[-1]
        assert any("example.test" in part for part in ssh_cmd)
        assert "dummy key content" not in ssh_cmd[-1]
        assert cleanup_cmd[-1].startswith("rm -f -- /tmp/bybit_alert_upload_")
        temp_name = cleanup_cmd[-1].split("-- ", 1)[1]
        assert temp_name in scp_cmd[-1] and temp_name in ssh_cmd[-1]

    def test_remote_failure_returns_error_and_still_cleans_temp(self, tmp_path):
        src = tmp_path / "alerts.json"
        src.write_text(json.dumps({
            "symbol": "BTCUSDT", "direction": "up", "price": 65000,
            "scenario": "Рост",
        }), encoding="utf-8")
        key = tmp_path / "id_ed25519"
        key.write_text("dummy", encoding="utf-8")
        kh = tmp_path / "known_hosts"
        kh.write_text("hosts", encoding="utf-8")
        calls: list[list[str]] = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            if "import_alerts.py" in " ".join(cmd):
                return SimpleNamespace(returncode=255, stdout=b"", stderr=b"ssh: connection lost")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        report, code = ua.upload_alerts(
            src, host="example.test", key=key, known_hosts=kh, apply=True, runner=runner,
        )

        assert code == 1 and report["ok"] is False
        assert "connection lost" in report["errors"][0]["message"]
        assert len(calls) == 3 and calls[-1][-1].startswith("rm -f -- ")

    def test_print_report_never_includes_key_material(self, capsys):
        ua.print_report({
            "ok": True, "applied": True, "total_valid": 18, "added": 1, "updated": 17,
            "backup": "/x", "service": {"name": "svc", "state_after": "active"}, "errors": [],
        })
        out = capsys.readouterr().out
        assert "добавлено 1" in out and "обновлено 17" in out
        assert "active" in out