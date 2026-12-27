"""Environment of the dev harness (never used in production)."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".data"
DB_PATH = DATA / "dev.db"
FAKE_TELEGRAM_PORT = 8081
API_PORT = 8000

# bot id -> (token, first name, username)
BOTS = {
    7001: ("7001:AAdev_support_token_0001", "TeleEye Support", "teleeye_support_bot"),
    7002: ("7002:AAdev_sales_token_00002", "Sales Assistant", "teleeye_sales_bot"),
    7003: ("7003:AAdev_ops_token_000003", "Ops Alerts", "teleeye_ops_bot"),
}
PASSWORD = "Dev-pass-123"
WEBHOOK_SECRETS = {bot_id: f"dev-secret-{bot_id}" for bot_id in BOTS}


def apply_defaults(db_path: Path = DB_PATH) -> None:
    """Settings the API reads at import time; real environment variables win."""
    DATA.mkdir(parents=True, exist_ok=True)
    defaults = {
        "ALLOWED_ORIGINS": "http://localhost:5173,http://127.0.0.1:5173,http://127.0.0.1:8000",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "API_URL": f"http://127.0.0.1:{API_PORT}",
        "API_PREFIX": "/api",
        "JWT_SECRET": "dev-jwt-secret-dev-jwt-secret-dev-jwt-secret",
        "AES_TOKEN": "dev-aes-token-dev-aes-token-dev-aes-token",
        "MAILER_URL": "http://127.0.0.1:9/mail",
        "MAILER_TOKEN": "dev",
        "TELEGRAM_API_URL": f"http://127.0.0.1:{FAKE_TELEGRAM_PORT}/bot",
        "TELEGRAM_API_FILE_URL": f"http://127.0.0.1:{FAKE_TELEGRAM_PORT}/file/bot",
        "RATE_LIMIT_READ": "100000/minute",
        "RATE_LIMIT_FILES": "100000/minute",
        "RATE_LIMIT_SEND": "1000/minute",
        "DEV_DB_PATH": str(db_path),
        "TZ": "UTC",
    }
    for key, value in defaults.items():
        os.environ.setdefault(key, value)
