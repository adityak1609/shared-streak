"""A narrow Telegram Bot API client with redacted delivery outcomes."""

import logging
import re

import httpx
from flask import current_app


BOT_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
BOT_NAME = re.compile(r"[A-Za-z0-9_]{5,32}")
SECRET_HEADER = re.compile(r"[A-Za-z0-9_-]{1,256}")

# HTTP client request log lines can include the bot token in the URL.
logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("httpcore").setLevel(logging.ERROR)


def bot_configured():
    cfg = current_app.config
    return bool(BOT_TOKEN.fullmatch(cfg["TELEGRAM_BOT_TOKEN"])
                and BOT_NAME.fullmatch(cfg["TELEGRAM_BOT_USERNAME"])
                and SECRET_HEADER.fullmatch(cfg["TELEGRAM_WEBHOOK_SECRET"]))


def telegram_request(token, method, payload):
    if not BOT_TOKEN.fullmatch(token):
        return "unconfigured"
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload,
            timeout=httpx.Timeout(2.5),
            follow_redirects=False,
        )
    except httpx.RequestError:
        # Timeouts are ambiguous. Telegram may have accepted a request.
        return "unknown"
    if response.status_code == 403:
        return "blocked"
    try:
        body = response.json()
    except ValueError:
        return "unknown"
    if response.is_success and isinstance(body, dict) and body.get("ok") is True:
        return "sent"
    if isinstance(body, dict) and body.get("error_code") == 403:
        return "blocked"
    return "failed" if response.status_code < 500 else "unknown"


def send_chat(chat_id, text, buttons=None):
    payload = {"chat_id": chat_id, "text": text}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[button] for button in buttons]}
    return telegram_request(current_app.config["TELEGRAM_BOT_TOKEN"], "sendMessage", payload)


def answer_callback(callback_id, text):
    return telegram_request(
        current_app.config["TELEGRAM_BOT_TOKEN"], "answerCallbackQuery",
        {"callback_query_id": callback_id, "text": text},
    )
