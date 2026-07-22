"""Встановлює/видаляє Telegram webhook.

Використання:
    python set_webhook.py          # встановити webhook на PUBLIC_URL/webhook
    python set_webhook.py delete  # видалити webhook (напр., щоб перейти на полінг)

Потребує TELEGRAM_BOT_TOKEN і PUBLIC_URL у .env (WEBHOOK_SECRET — бажано).
"""

from __future__ import annotations

import sys

import bot


def main() -> None:
    config = bot.get_config()

    if len(sys.argv) > 1 and sys.argv[1] == "delete":
        bot.tg_call("deleteWebhook", {"drop_pending_updates": True})
        print("Webhook видалено.")
        return

    if not config.public_url:
        raise SystemExit(
            "У .env не задано PUBLIC_URL (наприклад https://username.pythonanywhere.com)."
        )

    params: dict = {
        "url": f"{config.public_url}/webhook",
        "allowed_updates": ["message"],
        "drop_pending_updates": True,
    }
    if config.webhook_secret:
        params["secret_token"] = config.webhook_secret
    else:
        print("⚠️  WEBHOOK_SECRET не задано — раджу додати випадковий рядок у .env.")

    bot.tg_call("setWebhook", params)
    info = bot.tg_call("getWebhookInfo")
    print(f"Webhook встановлено: {info.get('url')}")
    if info.get("last_error_message"):
        print(f"Остання помилка Telegram: {info['last_error_message']}")


if __name__ == "__main__":
    main()
