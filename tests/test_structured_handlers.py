"""Тесты Telegram-слоя для сложных алертов: сообщение, файл, /list, сценарий."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.alerts import AlertRule, Asset
from src.parsers.structured_alerts import MAX_IMPORT_FILE_BYTES
from src.telegram.handlers import TelegramHandlers

pytestmark = pytest.mark.asyncio

CHAT_ID = 12345
TS = datetime(2026, 12, 22, 9, 45, tzinfo=UTC).timestamp()

CARD = (
    "=== ALERT ===\n"
    "symbol: BTCUSDT\n"
    "direction: up\n"
    "price: 65000\n"
    "scenario: Пробой сопротивления после ретеста\n"
    "note: 4H, объём выше среднего\n"
)

ZONE_CARD = (
    "=== ALERT ===\n"
    "symbol: eth\n"
    "direction: down\n"
    "zone: 3200-3300\n"
    "scenario: Отбой от зоны сопротивления\n"
)


def _make_handlers(manager: MagicMock | None = None) -> tuple[TelegramHandlers, MagicMock]:
    m = manager or MagicMock()
    if manager is None:
        m.add_alert.return_value = (True, False)
        m.get_all_alerts.return_value = []
    return TelegramHandlers(
        alerts_manager=m,
        allowed_chat_id=str(CHAT_ID),
        bybit_client=MagicMock(),
    ), m


def _text_update(text: str, chat_id: int = CHAT_ID) -> SimpleNamespace:
    reply = AsyncMock()
    message = SimpleNamespace(text=text, reply_text=reply)
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
    )


def _query_update() -> SimpleNamespace:
    query = SimpleNamespace(edit_message_text=AsyncMock(), answer=AsyncMock())
    return SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=CHAT_ID),
    )


def _doc_update(
    filename: str | None,
    content: bytes = b"",
    *,
    file_size: int | None | object = ...,
    get_file_error: Exception | None = None,
    chat_id: int = CHAT_ID,
) -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    tg_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(content)),
    )
    if get_file_error is not None:
        get_file = AsyncMock(side_effect=get_file_error)
    else:
        get_file = AsyncMock(return_value=tg_file)
    size = len(content) if file_size is ... else file_size
    document = SimpleNamespace(
        file_name=filename, file_size=size, get_file=get_file,
    )
    reply = AsyncMock()
    message = SimpleNamespace(document=document, reply_text=reply)
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
    )
    return update, document, tg_file


class TestStructuredMessageImport:
    async def test_card_added_with_scenario(self):
        handlers, manager = _make_handlers()
        update = _text_update(CARD)

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once_with(
            "BTCUSDT", 65000.0, "up", "linear", "4H, объём выше среднего",
            price_low=None, price_high=None,
            scenario="Пробой сопротивления после ретеста",
        )
        text = update.message.reply_text.await_args.args[0]
        assert "Результат импорта" in text
        assert "Добавлено: <b>1</b>" in text
        assert "Пропущено" not in text
        assert "/list" in text

    async def test_card_zone_passed_to_manager(self):
        handlers, manager = _make_handlers()
        update = _text_update(ZONE_CARD)

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once_with(
            "ETHUSDT", 3250.0, "down", "linear", "",
            price_low=3200.0, price_high=3300.0,
            scenario="Отбой от зоны сопротивления",
        )

    async def test_fenced_json_message(self):
        handlers, manager = _make_handlers()
        payload = json.dumps([{
            "symbol": "BTCUSDT", "direction": "up", "price": 65000,
            "scenario": "Рост к 66500", "note": "4H",
        }], ensure_ascii=False)
        update = _text_update("```json\n" + payload + "\n```")

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once_with(
            "BTCUSDT", 65000.0, "up", "linear", "4H",
            price_low=None, price_high=None, scenario="Рост к 66500",
        )

    async def test_multiple_cards_and_replaced_count(self):
        handler_mock = MagicMock()
        handler_mock.add_alert.side_effect = [(True, False), (True, True)]
        handlers, manager = _make_handlers(handler_mock)
        update = _text_update(CARD + "\n" + ZONE_CARD)

        await handlers.handle_text(update, None)

        assert manager.add_alert.call_count == 2
        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>1</b>" in text
        assert "Обновлено: <b>1</b>" in text

    async def test_mixed_valid_and_invalid_reported(self):
        handlers, manager = _make_handlers()
        bad = (
            "=== ALERT ===\n"
            "symbol: ETHUSDT\ndirection: up\nprice: 3000\n"
        )
        update = _text_update(CARD + "\n" + bad)

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once()
        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>1</b>" in text
        assert "Пропущено карточек: <b>1</b>" in text
        assert "Карточка 2" in text
        assert "scenario" in text

    async def test_invalid_structured_message_does_not_fall_back_to_quick_parse(self):
        handlers, manager = _make_handlers()
        update = _text_update(
            "=== ALERT ===\n"
            "symbol: BTCUSDT\ndirection: up\nprice: 65000\n"
        )

        await handlers.handle_text(update, None)

        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert "Пропущено карточек: <b>1</b>" in text
        assert "scenario" in text

    async def test_multiple_field_errors_count_as_one_rejected_card(self):
        handlers, manager = _make_handlers()
        # Одна карточка без обязательных полей: 4 причины, но это один пропуск.
        update = _text_update("=== ALERT ===\nnote: только заметка\n")

        await handlers.handle_text(update, None)

        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>0</b>" in text
        assert "Пропущено карточек: <b>1</b>" in text
        assert text.count("Карточка 1") == 4
    async def test_manager_save_failure_counted_as_skipped(self):
        manager_mock = MagicMock()
        manager_mock.add_alert.return_value = (False, False)
        handlers, manager = _make_handlers(manager_mock)
        update = _text_update(CARD)

        await handlers.handle_text(update, None)

        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>0</b>" in text
        assert "Пропущено карточек: <b>1</b>" in text
        assert "не сохранилось" in text

    async def test_error_details_are_html_escaped(self):
        handlers, _ = _make_handlers()
        update = _text_update(
            "=== ALERT ===\n"
            "symbol: BTCUSDT\ndirection: up\nprice: 65000\nscenario: Рост\n"
            "<script>: x\n"
        )

        await handlers.handle_text(update, None)

        text = update.message.reply_text.await_args.args[0]
        assert "неизвестное поле" in text
        assert "&lt;script&gt;" in text
        assert "<script>" not in text

    async def test_old_quick_single_line_still_uses_legacy_path(self):
        handlers, manager = _make_handlers()
        update = _text_update("BTC 65000 up пробой")

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once_with(
            "BTCUSDT", 65000.0, "up", "linear", "пробой",
            price_low=None, price_high=None,
        )
        assert "Добавлено" in update.message.reply_text.await_args.args[0]

    async def test_old_quick_zone_line_still_works(self):
        handlers, manager = _make_handlers()
        update = _text_update("BTC 64000-66500 up зона")

        await handlers.handle_text(update, None)

        manager.add_alert.assert_called_once_with(
            "BTCUSDT", 65250.0, "up", "linear", "зона",
            price_low=64000.0, price_high=66500.0,
        )


class TestDocumentImport:
    async def test_txt_file_added(self):
        handlers, manager = _make_handlers()
        update, _, _ = _doc_update("alerts.txt", CARD.encode("utf-8"))

        await handlers.handle_document(update, None)

        manager.add_alert.assert_called_once_with(
            "BTCUSDT", 65000.0, "up", "linear", "4H, объём выше среднего",
            price_low=None, price_high=None,
            scenario="Пробой сопротивления после ретеста",
        )
        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>1</b>" in text

    async def test_json_file_with_multiple_alerts(self):
        handlers, manager = _make_handlers()
        payload = json.dumps({"alerts": [
            {"symbol": "BTCUSDT", "direction": "up", "price": 65000,
             "scenario": "Рост"},
            {"symbol": "ETHUSDT", "direction": "down", "price_low": 3200,
             "price_high": 3300, "scenario": "Отбой"},
        ]}, ensure_ascii=False).encode("utf-8")
        update, _, _ = _doc_update("alerts.json", payload)

        await handlers.handle_document(update, None)

        assert manager.add_alert.call_count == 2
        text = update.message.reply_text.await_args.args[0]
        assert "Добавлено: <b>2</b>" in text

    async def test_md_file_with_markdown_heading(self):
        handlers, manager = _make_handlers()
        content = ("# Шаблон\n\n## ALERT\nsymbol: SOLUSDT\ndirection: up\n"
                   "price: 150\nscenario: Рост\n").encode()
        update, _, _ = _doc_update("alerts.md", content)

        await handlers.handle_document(update, None)

        manager.add_alert.assert_called_once()
        assert manager.add_alert.call_args.args[0] == "SOLUSDT"

    @pytest.mark.parametrize("name", ["alerts.exe", "alerts.csv", "alerts.yml", "alerts", None])
    async def test_unsupported_extension_rejected_before_download(self, name):
        handlers, manager = _make_handlers()
        update, document, _ = _doc_update(name, CARD.encode("utf-8"))

        await handlers.handle_document(update, None)

        document.get_file.assert_not_awaited()
        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert ".json" in text and ".txt" in text and ".md" in text

    async def test_declared_oversized_file_rejected_before_download(self):
        handlers, manager = _make_handlers()
        update, document, _ = _doc_update(
            "alerts.txt", CARD.encode("utf-8"),
            file_size=MAX_IMPORT_FILE_BYTES + 1,
        )

        await handlers.handle_document(update, None)

        document.get_file.assert_not_awaited()
        manager.add_alert.assert_not_called()
        assert "больше" in update.message.reply_text.await_args.args[0]

    async def test_actual_oversized_download_rejected(self):
        handlers, manager = _make_handlers()
        content = b"x" * (MAX_IMPORT_FILE_BYTES + 1)
        update, _, _ = _doc_update("alerts.txt", content, file_size=None)

        await handlers.handle_document(update, None)

        manager.add_alert.assert_not_called()
        assert "больше" in update.message.reply_text.await_args.args[0]

    async def test_download_error_is_reported_without_leaks(self):
        handlers, manager = _make_handlers()
        update, _, _ = _doc_update(
            "alerts.txt", b"", get_file_error=RuntimeError("secret-token-123"),
        )

        await handlers.handle_document(update, None)

        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert "Не удалось скачать файл" in text
        assert "secret-token-123" not in text

    async def test_invalid_file_format_reports_reason(self):
        handlers, manager = _make_handlers()
        update, _, _ = _doc_update("alerts.txt", b"BTC 65000 up\n")

        await handlers.handle_document(update, None)

        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert "Пропущено карточек: <b>1</b>" in text
        assert "ALERT" in text

    async def test_invalid_json_file_reports_reason(self):
        handlers, manager = _make_handlers()
        update, _, _ = _doc_update("alerts.json", b'{"symbol": "BTCUSDT",}')

        await handlers.handle_document(update, None)

        manager.add_alert.assert_not_called()
        text = update.message.reply_text.await_args.args[0]
        assert "JSON" in text
        assert "Пропущено карточек: <b>1</b>" in text

    async def test_wrong_chat_ignored(self):
        handlers, manager = _make_handlers()
        update, document, _ = _doc_update(
            "alerts.txt", CARD.encode("utf-8"), chat_id=99999,
        )

        await handlers.handle_document(update, None)

        document.get_file.assert_not_awaited()
        manager.add_alert.assert_not_called()
        update.message.reply_text.assert_not_awaited()


class TestListAlertFormat:
    def _asset(self, **kwargs) -> list[Asset]:
        defaults = dict(
            price=65000.0, direction="up", created_at=TS,
            scenario="Пробой сопротивления после ретеста",
            setup_note="4H, объём выше среднего",
        )
        defaults.update(kwargs)
        return [Asset(symbol="BTCUSDT", category="linear", alerts=[AlertRule(**defaults)])]

    async def test_list_shows_created_time_and_scenario(self):
        handlers, manager = _make_handlers()
        manager.get_all_alerts.return_value = self._asset()
        update = _query_update()

        await handlers._show_list(update, None, page=0)

        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "🕒 Добавлен: 22.12.2026 09:45 UTC (" in text
        assert "🎯 Сценарий: Пробой сопротивления после ретеста" in text
        assert "📝 Заметка: 4H, объём выше среднего" in text

    async def test_list_legacy_alert_shows_note_and_unknown_time(self):
        handlers, manager = _make_handlers()
        manager.get_all_alerts.return_value = self._asset(
            created_at=0.0, scenario="", setup_note="старый пробой",
        )
        update = _query_update()

        await handlers._show_list(update, None, page=0)

        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "🕒 Добавлен: неизвестно" in text
        assert "📝 Сетап: старый пробой" in text
        assert "Сценарий:" not in text

    async def test_list_escapes_scenario_and_note(self):
        handlers, manager = _make_handlers()
        manager.get_all_alerts.return_value = self._asset(
            scenario="Пробой <script> & рост",
            setup_note="Заметка <b>x</b> & y",
        )
        update = _query_update()

        await handlers._show_list(update, None, page=0)

        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "Пробой &lt;script&gt; &amp; рост" in text
        assert "Заметка &lt;b&gt;x&lt;/b&gt; &amp; y" in text
        assert "<script>" not in text
        assert "<b>x</b>" not in text

    async def test_list_truncates_long_preview(self):
        handlers, manager = _make_handlers()
        handler = handlers
        long_scenario = "А" * 300
        manager.get_all_alerts.return_value = self._asset(
            scenario=long_scenario, setup_note="",
        )
        update = _query_update()

        await handler._show_list(update, None, page=0)

        text = update.callback_query.edit_message_text.await_args.args[0]
        preview = "А" * (handler.LIST_PREVIEW_LENGTH - 1) + "…"
        assert preview in text
        assert long_scenario not in text