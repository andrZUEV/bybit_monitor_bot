"""Тесты кнопки «Удалить все алерты» в меню алертов: подтверждение и очистка."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.alerts import AlertRule, Asset
from src.telegram.handlers import TelegramHandlers

pytestmark = pytest.mark.asyncio

CHAT_ID = 12345


def _assets() -> list[Asset]:
    return [
        Asset(symbol="BTCUSDT", category="linear", alerts=[
            AlertRule(price=65000.0, direction="up", scenario="Рост"),
            AlertRule(price=68000.0, direction="up", scenario="Пробой"),
        ]),
        Asset(symbol="ETHUSDT", category="linear", alerts=[
            AlertRule(price=3200.0, direction="down"),
        ]),
    ]


def _callback(data: str, chat_id: int = CHAT_ID) -> SimpleNamespace:
    query = SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=chat_id),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id),
    )


def _callbacks(markup) -> list[str]:
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
    ]


def _handlers(assets: list[Asset]) -> tuple[TelegramHandlers, MagicMock]:
    manager = MagicMock()
    manager.get_all_alerts.return_value = assets
    handlers = TelegramHandlers(
        alerts_manager=manager,
        allowed_chat_id=str(CHAT_ID),
        bybit_client=MagicMock(),
    )
    return handlers, manager


class TestClearAllConfirmation:
    async def test_confirm_does_not_delete_and_shows_count(self):
        handlers, manager = _handlers(_assets())
        update = _callback("alerts_clear_confirm")

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_not_called()
        query = update.callback_query
        query.answer.assert_awaited_once()
        text = query.edit_message_text.await_args.args[0]
        assert "Удалить все алерты?" in text
        assert "Активных алертов: <b>3</b>" in text
        assert "Символов: <b>2</b>" in text
        assert "необратимо" in text
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert _callbacks(markup) == ["alerts_clear_yes", "menu_list"]

    async def test_confirm_without_alerts_does_not_offer_deletion(self):
        handlers, manager = _handlers([])
        update = _callback("alerts_clear_confirm")

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_not_called()
        query = update.callback_query
        text = query.edit_message_text.await_args.args[0]
        assert "Активных алертов нет" in text
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert "alerts_clear_yes" not in _callbacks(markup)

    async def test_cancel_returns_to_list_without_deleting(self):
        handlers, manager = _handlers(_assets())
        update = _callback("menu_list")

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_not_called()
        manager.remove_all_alerts_for_symbol.assert_not_called()
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "Алерты" in text and "всего 3" in text


class TestClearAllExecution:
    async def test_yes_clears_everything_and_reports_count(self):
        handlers, manager = _handlers(_assets())
        update = _callback("alerts_clear_yes")

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_called_once_with()
        manager.remove_all_alerts_for_symbol.assert_not_called()
        manager.remove_alert.assert_not_called()
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "Все алерты удалены" in text
        assert "Удалено активных алертов: <b>3</b>" in text
        markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        assert "menu_list" in _callbacks(markup)

    async def test_yes_when_already_empty_is_idempotent(self):
        handlers, manager = _handlers([])
        update = _callback("alerts_clear_yes")

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_not_called()
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "уже нет" in text

    async def test_wrong_chat_cannot_clear(self):
        handlers, manager = _handlers(_assets())
        update = _callback("alerts_clear_yes", chat_id=99999)

        await handlers.handle_callback(update, None)

        manager.clear_all.assert_not_called()
        text = update.callback_query.edit_message_text.await_args.args[0]
        assert "Доступ запрещён" in text


class TestAlertsMenuHasGlobalClear:
    async def test_list_keyboard_starts_with_global_clear(self):
        handlers, manager = _handlers(_assets())
        update = _callback("menu_list")

        await handlers._show_list(update, None, page=0)

        markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].callback_data == "alerts_clear_confirm"
        assert markup.inline_keyboard[0][0].text == "🗑 Удалить все алерты"
        # Существующие удаления по символам и по одному алерту остались.
        callbacks = _callbacks(markup)
        assert "del_all_BTCUSDT" in callbacks
        assert any(c.startswith("del|BTCUSDT|65000.0|up|0") for c in callbacks)