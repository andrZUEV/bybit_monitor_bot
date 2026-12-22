"""Тесты парсера сложных алертов: карточки, JSON, файлы, ошибки валидации."""
from __future__ import annotations

import json

import pytest

from src.core.alerts import MAX_NOTE_LENGTH, MAX_SCENARIO_LENGTH
from src.parsers.structured_alerts import (
    MAX_IMPORT_ALERTS,
    MAX_IMPORT_FILE_BYTES,
    parse_structured_file,
    parse_structured_text,
)

CARD = """=== ALERT ===
symbol: BTCUSDT
direction: up
price: 65000
scenario: Пробой сопротивления после ретеста, цель 66500
note: 4H, объём выше среднего
"""


def _messages(result) -> str:
    return " | ".join(i.message for i in result.errors)


class TestTextCards:
    def test_single_point_card(self):
        result = parse_structured_text(CARD)

        assert result is not None
        assert not result.errors
        assert len(result.valid) == 1
        a = result.valid[0]
        assert (a.symbol, a.direction, a.price) == ("BTCUSDT", "up", 65000.0)
        assert a.scenario == "Пробой сопротивления после ретеста, цель 66500"
        assert a.setup_note == "4H, объём выше среднего"
        assert a.category == "linear"
        assert a.price_low is None and a.price_high is None

    def test_zone_long_dash_and_aliases(self):
        result = parse_structured_text(
            "=== ALERT ===\n"
            "symbol: btc\n"
            "direction: long\n"
            "zone: 64000–65000\n"
            "scenario: Ретест зоны и рост к 66k\n"
            "category: spot\n"
        )

        assert result is not None and not result.errors
        a = result.valid[0]
        assert a.symbol == "BTCUSDT"
        assert a.direction == "up"
        assert a.category == "spot"
        assert (a.price_low, a.price_high) == (64000.0, 65000.0)
        assert a.price == 64500.0
        assert a.price_label() == "64,000.00–65,000.00"

    def test_markdown_fence_and_preamble_ignored(self):
        text = (
            "Вот алерт, который можно добавить:\n"
            "```alert\n" + CARD + "```\n"
        )
        result = parse_structured_text(text)

        assert result is not None and not result.errors
        assert len(result.valid) == 1

    def test_markdown_heading_variant(self):
        result = parse_structured_text(
            "## ALERT\n"
            "symbol: ETHUSDT\n"
            "direction: down\n"
            "price: 3200\n"
            "scenario: Отбой от сопротивления\n"
        )

        assert result is not None and not result.errors
        assert result.valid[0].direction == "down"

    def test_multiple_cards(self):
        text = CARD + "\n" + (
            "=== ALERT ===\n"
            "symbol: eth\n"
            "direction: down\n"
            "zone: 3200-3300\n"
            "scenario: Реакция от зоны сопротивления\n"
        )
        result = parse_structured_text(text)

        assert result is not None and not result.errors
        assert [a.symbol for a in result.valid] == ["BTCUSDT", "ETHUSDT"]
        assert result.valid[1].price == 3250.0

    def test_colon_in_values_is_preserved(self):
        result = parse_structured_text(
            "=== ALERT ===\n"
            "symbol: BTCUSDT\n"
            "direction: up\n"
            "price: 65000\n"
            "scenario: План: вход после ретеста\n"
            "note: Стоп: 63000 | Тейк: 67000\n"
        )

        assert result is not None and not result.errors
        assert result.valid[0].scenario == "План: вход после ретеста"
        assert result.valid[0].setup_note == "Стоп: 63000 | Тейк: 67000"

    def test_restart_header_card_is_not_part_of_previous(self):
        result = parse_structured_text(
            CARD + "=== ALERT ===\nsymbol: ETHUSDT\ndirection: up\n"
            "price: 3000\nscenario: Рост\n"
        )
        assert result is not None and not result.errors
        assert result.valid[0].setup_note == "4H, объём выше среднего"
        assert result.valid[1].setup_note == ""

    @pytest.mark.parametrize("bad_line", [
        "entry: 65000\n", "foo: bar\n", "symbol: ETHUSDT\n", "строка без двоеточия\n",
    ])
    def test_syntax_errors_skip_only_bad_card(self, bad_line):
        bad = (
            "=== ALERT ===\n"
            "symbol: BTCUSDT\ndirection: up\nprice: 65000\nscenario: Рост\n"
            + bad_line
        )
        result = parse_structured_text(bad + "\n" + CARD)

        assert result is not None
        assert len(result.valid) == 1 and result.valid[0].symbol == "BTCUSDT"
        assert result.valid[0].scenario.startswith("Пробой")
        assert len(result.errors) == 1
        assert "Карточка 1" in result.errors[0].location

    def test_missing_scenario_rejects_card(self):
        result = parse_structured_text(
            "=== ALERT ===\n"
            "symbol: BTCUSDT\ndirection: up\nprice: 65000\n"
        )

        assert result is not None
        assert not result.valid
        assert "scenario" in _messages(result)

    def test_missing_price_and_zone_rejected(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\nscenario: Рост\n"
        )
        assert result is not None and not result.valid
        assert "price" in _messages(result)

    def test_price_and_zone_together_rejected(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\nprice: 65000\n"
            "zone: 64000-65000\nscenario: Рост\n"
        )
        assert result is not None and not result.valid
        assert "price" in _messages(result)

    @pytest.mark.parametrize("zone", ["65000-64000", "65000-65000", "abc", "100"])
    def test_bad_zone_rejected(self, zone):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\n"
            f"zone: {zone}\nscenario: Рост\n"
        )
        assert result is not None and not result.valid
        assert "zone" in _messages(result)

    @pytest.mark.parametrize("price", ["0", "-5", "abc", "nan", "inf"])
    def test_bad_price_rejected(self, price):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\n"
            f"price: {price}\nscenario: Рост\n"
        )
        assert result is not None and not result.valid

    def test_non_usdt_symbol_rejected(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDC\ndirection: up\nprice: 65000\nscenario: Рост\n"
        )
        assert result is not None and not result.valid
        assert "USDT" in _messages(result)

    def test_bad_direction_and_category_rejected(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: sideways\nprice: 65000\n"
            "scenario: Рост\ncategory: futures\n"
        )
        assert result is not None and not result.valid
        messages = _messages(result)
        assert "direction" in messages and "category" in messages

    def test_scenario_length_limit(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\nprice: 65000\n"
            f"scenario: {'я' * (MAX_SCENARIO_LENGTH + 1)}\n"
        )
        assert result is not None and not result.valid
        assert str(MAX_SCENARIO_LENGTH) in _messages(result)

    def test_note_length_limit(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\ndirection: up\nprice: 65000\n"
            f"scenario: Рост\nnote: {'x' * (MAX_NOTE_LENGTH + 1)}\n"
        )
        assert result is not None and not result.valid
        assert str(MAX_NOTE_LENGTH) in _messages(result)

    def test_duplicate_field_rejected(self):
        result = parse_structured_text(
            "=== ALERT ===\nsymbol: BTCUSDT\nsymbol: ETHUSDT\n"
            "direction: up\nprice: 65000\nscenario: Рост\n"
        )
        assert result is not None and not result.valid
        assert "дважды" in _messages(result)

    def test_too_many_cards_rejected(self):
        text = CARD * (MAX_IMPORT_ALERTS + 1)
        result = parse_structured_text(text)
        assert result is not None and not result.valid
        assert "слишком много" in _messages(result)


class TestJson:
    def test_single_object(self):
        result = parse_structured_text(json.dumps({
            "symbol": "BTCUSDT", "direction": "up", "price": 65000,
            "scenario": "Пробой хая", "note": "4H",
        }))
        assert result is not None and not result.errors
        a = result.valid[0]
        assert (a.symbol, a.price, a.scenario, a.setup_note) == (
            "BTCUSDT", 65000.0, "Пробой хая", "4H",
        )

    def test_array_with_bounds(self):
        result = parse_structured_text(json.dumps([
            {"symbol": "btc", "direction": "short", "price_low": 64000,
             "price_high": 65000, "scenario": "Отбой вниз"},
            {"symbol": "ETHUSDT", "direction": "any", "zone": "3200-3300",
             "scenario": "Реакция от зоны", "category": "spot"},
        ], ensure_ascii=False))
        assert result is not None and not result.errors
        assert [a.symbol for a in result.valid] == ["BTCUSDT", "ETHUSDT"]
        assert result.valid[0].direction == "down"
        assert result.valid[0].price == 64500.0
        assert result.valid[1].direction == "any"
        assert result.valid[1].category == "spot"

    def test_zone_as_list(self):
        result = parse_structured_text(json.dumps({
            "symbol": "SOLUSDT", "direction": "up", "zone": [150, 160],
            "scenario": "Рост",
        }))
        assert result is not None and not result.errors
        assert (result.valid[0].price_low, result.valid[0].price_high) == (150.0, 160.0)

    def test_envelope(self):
        result = parse_structured_text(json.dumps({"alerts": [
            {"symbol": "BTCUSDT", "direction": "up", "price": 65000, "scenario": "Рост"},
        ]}, ensure_ascii=False))
        assert result is not None and not result.errors and len(result.valid) == 1

    def test_fenced_json(self):
        payload = json.dumps({"symbol": "BTCUSDT", "direction": "up",
                              "price": 65000, "scenario": "Рост"})
        result = parse_structured_text("Вот:\n```json\n" + payload + "\n```\n")
        assert result is not None and not result.errors and len(result.valid) == 1

    def test_invalid_json_syntax(self):
        result = parse_structured_text('{"symbol": "BTCUSDT",}')
        assert result is not None and not result.valid
        assert "JSON" in result.errors[0].location

    @pytest.mark.parametrize("payload", [
        json.dumps([1, 2]),
        json.dumps({"alerts": "нет"}),
        json.dumps({"alerts": []}),
        json.dumps({"alerts": [], "version": 1}),
        json.dumps({"symbol": "BTCUSDT"}),
    ])
    def test_bad_envelope_or_items(self, payload):
        result = parse_structured_text(payload)
        assert result is not None
        assert not result.valid
        assert result.errors
        assert result is not None

    def test_unknown_field_including_created_at_rejected(self):
        result = parse_structured_text(json.dumps({
            "symbol": "BTCUSDT", "direction": "up", "price": 65000,
            "scenario": "Рост", "created_at": 1,
        }))
        assert result is not None and not result.valid
        assert "created_at" in _messages(result)

    def test_wrong_types_rejected(self):
        result = parse_structured_text(json.dumps({
            "symbol": 123, "direction": 1, "price": True,
            "scenario": ["x"], "note": 5,
        }))
        assert result is not None and not result.valid
        messages = _messages(result)
        assert all(k in messages for k in ("symbol", "direction", "price", "scenario", "note"))

    def test_bounds_missing_one_side(self):
        result = parse_structured_text(json.dumps({
            "symbol": "BTCUSDT", "direction": "up", "price_low": 100,
            "scenario": "Рост",
        }))
        assert result is not None and not result.valid and "zone" in _messages(result)

    def test_valid_and_invalid_items_mixed(self):
        result = parse_structured_text(json.dumps([
            {"symbol": "BTCUSDT", "direction": "up", "price": 65000, "scenario": "Рост"},
            {"symbol": "ETHUSDT", "direction": "up", "price": 3000},
        ], ensure_ascii=False))
        assert result is not None
        assert len(result.valid) == 1 and result.valid[0].symbol == "BTCUSDT"
        assert len(result.errors) == 1 and result.errors[0].location == "Алерт 2"

    def test_too_many_items_rejected(self):
        items = [{"symbol": "BTCUSDT", "direction": "up", "price": i + 1,
                  "scenario": "Рост"} for i in range(MAX_IMPORT_ALERTS + 1)]
        result = parse_structured_text(json.dumps(items))
        assert result is not None and not result.valid
        assert "слишком много" in _messages(result)


class TestDetection:
    @pytest.mark.parametrize("text", [
        "BTC 65000 up пробой",
        "BTC 65000 up\nETH 3200 down",
        "просто текст",
        "",
        "```alert\nBTC 65000 up\n```",
    ])
    def test_legacy_and_plain_text_not_detected(self, text):
        assert parse_structured_text(text) is None


class TestFiles:
    def test_txt_file(self):
        result = parse_structured_file("alerts.txt", CARD.encode("utf-8"))
        assert len(result.valid) == 1 and not result.errors

    def test_md_file_with_bom(self):
        content = ("\ufeff# Алерты\n\n" + CARD).encode("utf-8")
        result = parse_structured_file("alerts.md", content)
        assert len(result.valid) == 1 and not result.errors

    def test_json_file(self):
        content = json.dumps([{"symbol": "BTCUSDT", "direction": "up",
                               "price": 65000, "scenario": "Рост"}]).encode("utf-8")
        result = parse_structured_file("alerts.json", content)
        assert len(result.valid) == 1 and not result.errors

    @pytest.mark.parametrize("name", ["alerts.yml", "alerts.csv", "alerts.exe", "alerts"])
    def test_unsupported_extension(self, name):
        result = parse_structured_file(name, CARD.encode("utf-8"))
        assert not result.valid and "только .json" in result.errors[0].message

    def test_invalid_utf8(self):
        result = parse_structured_file("alerts.txt", b"\xff\xfe\x00")
        assert not result.valid and "UTF-8" in result.errors[0].message

    def test_empty_file(self):
        result = parse_structured_file("alerts.json", b"   \n")
        assert not result.valid and "пуст" in result.errors[0].message

    def test_txt_without_header(self):
        result = parse_structured_file("alerts.txt", b"BTC 65000 up\n")
        assert not result.valid and "ALERT" in result.errors[0].message

    def test_oversized_file(self):
        result = parse_structured_file("alerts.txt", b"x" * (MAX_IMPORT_FILE_BYTES + 1))
        assert not result.valid and "большой" in result.errors[0].message
