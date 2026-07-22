"""Локальний запуск без webhook (для тестування на своєму комп'ютері).

На PythonAnywhere Free цей режим НЕ підходить (немає Always-on tasks) —
там використовуйте flask_app.py + webhook.

Використання: python polling.py
"""

from __future__ import annotations

import logging
import time

import bot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("polling")


def main() -> None:
    bot.get_config()  # рання валідація .env
    bot.tg_call("deleteWebhook", {"drop_pending_updates": False})
    logger.info("Полінг запущено. Натисніть Ctrl+C для зупинки.")

    offset: int | None = None
    while True:
        try:
            params: dict = {"timeout": 50, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            updates = bot.tg_call("getUpdates", params, http_timeout=75)
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("getUpdates failed, retrying in 5s")
            time.sleep(5)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            try:
                bot.handle_update(update)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to handle update %s", update.get("update_id"))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Бота зупинено.")
