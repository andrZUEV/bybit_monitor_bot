"""
Telegram бот — запуск и отправка уведомлений.

Версия 2.0:
- Тип bybit_client: Optional[BybitClient] (был Optional[Any])
- Убран дублирующий импорт BybitClient внутри __init__
- Явный Optional[BybitClient] в сигнатуре
"""

import asyncio
import json
import logging
import sys
import threading
import time

import requests
from telegram.error import TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from src.api.bybit_client import BybitClient
from src.core.alerts import AlertsManager
from src.telegram.handlers import TelegramHandlers
from telegram import InlineKeyboardMarkup, Update

logger = logging.getLogger(__name__)


class TelegramBot:
    """
    Telegram бот для управления алертами и отправки уведомлений.
    """

    def __init__(
        self,
        token: str,
        allowed_chat_id: str,
        alerts_manager: AlertsManager,
        bybit_client: BybitClient | None = None,
    ):
        self.token = token
        self.allowed_chat_id = allowed_chat_id
        self.alerts_manager = alerts_manager

        # Если клиент не передан — создаём свой (для обратной совместимости)
        self.bybit_client = bybit_client or BybitClient()

        self.handlers = TelegramHandlers(
            alerts_manager=alerts_manager,
            allowed_chat_id=allowed_chat_id,
            bybit_client=self.bybit_client,
        )

        self._application: Application | None = None
        self._thread: threading.Thread | None = None
        self._running = True

    # ==================== СБОРКА ====================

    def _build_application(self) -> Application:
        """Создаёт и настраивает Application."""
        app = Application.builder().token(self.token).build()

        # Команды
        app.add_handler(CommandHandler("start", self.handlers.start_cmd))
        app.add_handler(CommandHandler("menu", self.handlers.menu_cmd))
        app.add_handler(CommandHandler("list", self.handlers.list_cmd))
        app.add_handler(CommandHandler("help", self.handlers.help_cmd))
        app.add_handler(CommandHandler("settings", self.handlers.settings_cmd))

        # Callback'и inline-кнопок
        app.add_handler(CallbackQueryHandler(self.handlers.handle_callback))

        # Текстовые сообщения (не команды)
        app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.handlers.handle_text)
        )

        # Файлы со сложными алертами (.json / .txt / .md)
        app.add_handler(
            MessageHandler(filters.Document.ALL, self.handlers.handle_document)
        )

        return app

    # ==================== ЗАПУСК / ОСТАНОВКА ====================

    def start(self):
        """Запускает бота (блокирующий вызов)."""
        logger.info("🤖 Telegram бот запускается...")
        self._application = self._build_application()

        # Python 3.12+: создаём event loop явно
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            loop.run_until_complete(self._run_async())
        except KeyboardInterrupt:
            logger.info("🛑 Бот остановлен пользователем (KeyboardInterrupt)")
        except Exception as e:
            logger.error(f"Ошибка бота: {e}", exc_info=True)
            raise
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _run_async(self):
        """Async-обёртка запуска и остановки."""
        # Retry на TimedOut (флапающий VPN/сеть). 3 попытки с паузой 5с.
        for attempt in range(1, 4):
            try:
                await self._application.initialize()
                break
            except TimedOut as e:
                if attempt >= 3:
                    logger.error(
                        f"❌ Telegram: TimedOut после 3 попыток: {e}"
                    )
                    raise
                logger.warning(
                    f"⚠️ Telegram: TimedOut (попытка {attempt}/3). "
                    f"Пауза 5с и повтор..."
                )
                await asyncio.sleep(5.0)

        await self._application.start()
        await self._application.updater.start_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )

        try:
            while self._running:
                await asyncio.sleep(1)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            if self._application.updater.running:
                await self._application.updater.stop()
            await self._application.stop()
            await self._application.shutdown()

    def start_async(self):
        """Запускает бота в отдельном потоке (неблокирующий)."""
        self._thread = threading.Thread(
            target=self.start, daemon=True, name="TelegramBot"
        )
        self._thread.start()
        logger.info("🤖 Telegram бот запущен в фоновом потоке")

    def stop(self):
        """Останавливает бота."""
        self._running = False
        logger.info("🛑 Сигнал остановки бота отправлен...")

    # ==================== ОТПРАВКА СООБЩЕНИЙ ====================

    def send_alert(self, message: str, reply_markup=None) -> bool:
        """
        Отправляет сообщение в Telegram (можно вызывать из любого потока).

        Две попытки: при сетевой ошибке/429 ждём 1–2 с и повторяем.
        На 400 (например, битый HTML) не ретраим — это не лечится повтором.
        В логи не попадает URL с токеном: только тип исключения.
        """
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.allowed_chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        # Telegram ожидает JSON-строку для клавиатуры
        if reply_markup:
            if isinstance(reply_markup, InlineKeyboardMarkup):
                payload["reply_markup"] = json.dumps(reply_markup.to_dict())
            else:
                payload["reply_markup"] = json.dumps(reply_markup)

        for attempt in (1, 2):
            try:
                response = requests.post(url, data=payload, timeout=10)
                try:
                    data = response.json()
                except ValueError:
                    logger.error(
                        "Ошибка отправки: не-JSON ответ (HTTP %s)",
                        response.status_code,
                    )
                    if attempt == 1:
                        time.sleep(1.0)
                        continue
                    return False

                if data.get("ok"):
                    logger.debug("Сообщение успешно отправлено в Telegram")
                    return True

                if response.status_code == 429:
                    retry_after = 1
                    params = data.get("parameters") or {}
                    try:
                        retry_after = int(params.get("retry_after", 1))
                    except (TypeError, ValueError):
                        retry_after = 1
                    wait = max(1, min(retry_after, 2))
                    logger.warning(
                        "Telegram 429: повтор через %s с (попытка %s/2)",
                        wait, attempt,
                    )
                    if attempt == 1:
                        time.sleep(wait)
                        continue
                    return False

                logger.error(
                    "Ошибка отправки: %s", data.get("description", "unknown")
                )
                return False

            except requests.exceptions.RequestException as e:
                if attempt == 2:
                    logger.error(
                        "Ошибка отправки алерта: %s", type(e).__name__
                    )
                    return False
                logger.warning(
                    "Сетевая ошибка отправки (%s), повтор через 1 с",
                    type(e).__name__,
                )
                time.sleep(1.0)
            except Exception as e:
                logger.error(
                    "Ошибка отправки алерта: %s", type(e).__name__
                )
                return False

        return False


# ==================== ТЕСТ ====================

if __name__ == "__main__":
    from src.utils.config import Config

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    ok, msg = Config.validate()
    if not ok:
        print(f"❌ {msg}")
        sys.exit(1)

    manager = AlertsManager(str(Config.ALERTS_FILE))

    bot = TelegramBot(
        token=Config.TELEGRAM_BOT_TOKEN,
        allowed_chat_id=Config.TELEGRAM_CHAT_ID,
        alerts_manager=manager,
    )

    print("📤 Отправляем тестовое сообщение...")
    bot.send_alert("🧪 <b>Тест</b>\nБот работает!")

    print("🤖 Запускаем бота. Нажмите Ctrl+C для остановки.\n")
    bot.start()