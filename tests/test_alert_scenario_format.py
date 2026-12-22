"""Тесты формата алертов v2: время добавления и краткий сценарий."""
from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest

from src.core.alerts import MAX_SCENARIO_LENGTH, AlertRule, AlertsManager
from src.core.analyzer import format_alert_message
from src.utils.formatting import format_created_at, truncate_text

TS = datetime(2026, 12, 22, 9, 45, tzinfo=UTC).timestamp()


def _evaluation() -> dict:
    return {
        "score": 5.5,
        "verdict": "💪 Strong",
        "signals": ["Паттерн: Пин-бар +2.0"],
        "filters": ["Уровень свежий"],
        "vol_ratio": 1.2,
        "rsi": 50.0,
        "touches": 2,
        "htf_trend": "up",
        "age_hours": 0.1,
        "pattern": None,
        "strength_score": 5,
        "details": [],
    }


class TestFormatCreatedAt:
    def test_utc_and_age_hours(self):
        text = format_created_at(TS, now=TS + 2 * 3600 + 5)
        assert text == "22.12.2026 09:45 UTC (2 ч назад)"

    @pytest.mark.parametrize(("delta", "age"), [
        (10, "только что"),
        (300, "5 мин назад"),
        (3 * 3600, "3 ч назад"),
        (3 * 86400, "3 дн. назад"),
    ])
    def test_age_buckets(self, delta, age):
        assert format_created_at(TS, now=TS + delta).endswith(f"({age})")

    def test_without_age(self):
        assert format_created_at(TS, with_age=False) == "22.12.2026 09:45 UTC"

    @pytest.mark.parametrize("value", [None, 0, -1, math.nan, math.inf, "abc"])
    def test_unknown_or_invalid(self, value):
        assert format_created_at(value) == "неизвестно"

    def test_future_timestamp_is_treated_as_just_now(self):
        assert format_created_at(TS, now=TS - 100).endswith("(только что)")


class TestTruncateText:
    def test_short_unchanged(self):
        assert truncate_text("пробой", 20) == "пробой"

    def test_exact_limit_unchanged(self):
        assert truncate_text("12345", 5) == "12345"

    def test_long_is_cut_with_ellipsis(self):
        assert truncate_text("0123456789", 5) == "0123…"

    def test_empty_and_zero_limit(self):
        assert truncate_text("", 10) == ""
        assert truncate_text("abc", 0) == ""
        assert truncate_text("abc", 1) == "…"


class TestAlertRuleScenario:
    def test_add_and_reload_scenario(self, tmp_path):
        path = str(tmp_path / "alerts.json")
        mgr = AlertsManager(path)
        ok, replaced = mgr.add_alert(
            "BTCUSDT", 65000.0, "up", scenario="Пробой после ретеста",
            setup_note="4H",
        )
        assert (ok, replaced) == (True, False)

        rule = mgr.get_all_alerts()[0].alerts[0]
        assert rule.scenario == "Пробой после ретеста"
        assert rule.created_at > 0

        reloaded = AlertsManager(path).get_all_alerts()[0].alerts[0]
        assert reloaded.scenario == "Пробой после ретеста"
        assert reloaded.setup_note == "4H"
        assert reloaded.created_at == rule.created_at

    def test_saved_json_contains_scenario(self, tmp_path):
        path = tmp_path / "alerts.json"
        AlertsManager(str(path)).add_alert(
            "ETHUSDT", 3200.0, "down", scenario="Отбой от сопротивления",
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        rule = data["assets"][0]["alerts"][0]
        assert rule["scenario"] == "Отбой от сопротивления"
        assert "created_at" in rule

    def test_old_record_without_new_fields(self):
        rule = AlertRule.from_dict({
            "price": 65000.0, "direction": "up", "setup_note": "old",
        })
        assert rule is not None
        assert rule.scenario == ""
        assert rule.created_at == 0.0
        assert format_created_at(rule.created_at) == "неизвестно"

    def test_scenario_is_truncated_like_note(self, tmp_path):
        mgr = AlertsManager(str(tmp_path / "alerts.json"))
        mgr.add_alert("BTCUSDT", 65000.0, "up", scenario="я" * (MAX_SCENARIO_LENGTH + 50))
        rule = mgr.get_all_alerts()[0].alerts[0]
        assert len(rule.scenario) == MAX_SCENARIO_LENGTH

    def test_replacement_updates_scenario_and_keeps_created_at(self, tmp_path):
        mgr = AlertsManager(str(tmp_path / "alerts.json"))
        mgr.add_alert("BTCUSDT", 65000.0, "up", setup_note="старое")
        old_rule = mgr.get_all_alerts()[0].alerts[0]
        old_rule.created_at = 1234.5

        ok, replaced = mgr.add_alert(
            "BTCUSDT", 65000.0, "up", setup_note="новое",
            scenario="Новый сценарий",
        )
        assert (ok, replaced) == (True, True)
        rule = mgr.get_all_alerts()[0].alerts[0]
        assert rule.scenario == "Новый сценарий"
        assert rule.setup_note == "новое"
        assert rule.created_at == 1234.5

    def test_quick_alert_without_scenario_still_works(self, tmp_path):
        mgr = AlertsManager(str(tmp_path / "alerts.json"))
        ok, _ = mgr.add_alert("BTCUSDT", 65000.0, "up", setup_note="пробой")
        rule = mgr.get_all_alerts()[0].alerts[0]
        assert ok and rule.scenario == "" and rule.setup_note == "пробой"


class TestFiredAlertFormat:
    def test_created_and_scenario_shown(self):
        msg = format_alert_message(
            symbol="BTCUSDT", level=65000.0, direction="up",
            current_price=65010.0, evaluation=_evaluation(),
            setup_note="4H", scenario="Пробой <хая> & ретест",
            alert_created_at=TS,
        )
        assert "🕒 Добавлен: 22.12.2026 09:45 UTC (" in msg
        assert "🎯 <b>Сценарий:</b> Пробой &lt;хая&gt; &amp; ретест" in msg
        assert "📝 <b>Сетап:</b> <code>4H</code>" in msg

    def test_legacy_call_without_new_args_unchanged(self):
        msg = format_alert_message(
            symbol="BTCUSDT", level=65000.0, direction="up",
            current_price=65010.0, evaluation=_evaluation(),
        )
        assert "🕒 Добавлен:" not in msg
        assert "Сценарий:" not in msg

    def test_unknown_created_at_explicitly_shown(self):
        msg = format_alert_message(
            symbol="BTCUSDT", level=65000.0, direction="up",
            current_price=65010.0, evaluation=_evaluation(),
            alert_created_at=0.0,
        )
        assert "🕒 Добавлен: неизвестно" in msg

class TestMonitorPassesAlertMetadata:
    def test_monitor_forwards_created_at_and_scenario(self):
        from unittest.mock import MagicMock, patch

        from src.core.alerts import Asset
        from src.core.monitor import AssetState, Monitor
        from src.core.settings import RuntimeSettings

        alerts = MagicMock()
        on_alert = MagicMock(return_value=True)
        client = MagicMock()
        # Нисходящее пересечение верхней границы зоны 100–105: 106 -> 104.
        client.get_klines.return_value = [
            [1, "100", "101", "99", "100", "1000"] for _ in range(5)
        ]
        monitor = Monitor(
            alerts_manager=alerts,
            on_alert_callback=on_alert,
            bybit_client=client,
            use_websocket=False,
            settings=RuntimeSettings(alert_min_score=float("-inf")),
        )
        monitor.cooldown_manager = MagicMock()
        monitor.cooldown_manager.can_send.return_value = True
        monitor.cooldown_manager.short_cooldown_active.return_value = False
        asset = Asset(symbol="BTCUSDT", category="linear", alerts=[AlertRule(
            price=102.5, direction="down", price_low=100.0, price_high=105.0,
            created_at=TS, scenario="Отбой от зоны",
        )])
        state = AssetState()
        state.prev_price = 106.0
        ticker = MagicMock(price=104.0, volume_24h=1000.0)

        with (
            patch("src.core.monitor.evaluate_alert", return_value=_evaluation()),
            patch("src.core.monitor.format_alert_message", return_value="MSG") as fmt,
        ):
            monitor._check_price_cross(asset, ticker, state)

        on_alert.assert_called_once()
        fmt.assert_called_once()
        kwargs = fmt.call_args.kwargs
        assert kwargs["alert_created_at"] == TS
        assert kwargs["scenario"] == "Отбой от зоны"
        assert kwargs["setup_note"] == ""