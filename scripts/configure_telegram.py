"""Register the HTTPS webhook using the deployed bot's environment."""

import os
from urllib.parse import urlsplit

from app.telegram_api import BOT_TOKEN, SECRET_HEADER, telegram_request


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    origin = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    parsed = urlsplit(origin)
    if not BOT_TOKEN.fullmatch(token) or not SECRET_HEADER.fullmatch(secret):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and a valid TELEGRAM_WEBHOOK_SECRET.")
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment):
        raise SystemExit("Set PUBLIC_BASE_URL to the deployed HTTPS origin.")
    result = telegram_request(token, "setWebhook", {
        "url": origin + "/webhooks/telegram",
        "secret_token": secret,
        "allowed_updates": ["message", "callback_query"],
        "max_connections": 4,
    })
    if result != "sent":
        raise SystemExit(f"Webhook registration outcome: {result}.")
    print("Telegram webhook registered.")


if __name__ == "__main__":
    main()
