"""Flask-застосунок для прийому Telegram webhook (PythonAnywhere-friendly).

На PythonAnywhere цей файл підключається через WSGI-конфіг (див. README.md).
Локально можна запустити: flask --app flask_app run
"""

from __future__ import annotations

import logging
from collections import OrderedDict

from flask import Flask, abort, jsonify, request

import bot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

app = Flask(__name__)

# Захист від повторної доставки update (Telegram ретраїть, якщо відповідь
# не прийшла швидко, а обробка довгого аудіо може тривати десятки секунд).
_seen_update_ids: OrderedDict[int, bool] = OrderedDict()
_SEEN_MAX = 500


@app.get("/")
def index():
    return jsonify(status="ok")


@app.post("/webhook")
def webhook():
    config = bot.get_config()

    if config.webhook_secret:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if header_secret != config.webhook_secret:
            abort(403)

    update = request.get_json(silent=True) or {}

    update_id = update.get("update_id")
    if update_id is not None:
        if update_id in _seen_update_ids:
            return jsonify(ok=True)
        _seen_update_ids[update_id] = True
        while len(_seen_update_ids) > _SEEN_MAX:
            _seen_update_ids.popitem(last=False)

    try:
        bot.handle_update(update)
    except Exception:  # noqa: BLE001
        # Завжди відповідаємо 200, щоб Telegram не зациклював доставку update.
        app.logger.exception("Failed to handle Telegram update")

    return jsonify(ok=True)
