from pydantic import HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_TITLE: str = "TeleEye"
    APP_VERSION: str = "1.0.0"

    ALLOWED_ORIGINS: str
    DATABASE_URL: SecretStr
    DATABASE_ECHO: bool = False

    API_URL: HttpUrl
    JWT_SECRET: SecretStr
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRES_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRES_DAYS: int = 30
    JWT_ISSUER: str | None = None
    JWT_AUDIENCE: str | None = None

    AES_TOKEN: SecretStr
    AES_TOKEN_SALT: SecretStr | None = None

    MAX_USER_SESSIONS: int = 30
    MAX_USER_BOTS: int = 10
    MAX_USER_BOT_LINKS: int = 30
    MAX_USER_FOLDERS: int = 20
    MAX_FOLDER_CHATS: int = 200

    # Rate limits use slowapi syntax. The ones below are keyed per user (verified JWT
    # subject, falling back to the client IP); auth endpoints keep their strict per-IP limits.
    RATE_LIMIT_READ: str = "600/minute"
    RATE_LIMIT_FILES: str = "600/minute"
    RATE_LIMIT_SEND: str = "30/minute"
    # Telegram delivers the updates of *all* bots from a handful of IP addresses, so this one
    # is keyed per IP and must be generous (it used to be a fixed 60/minute, after which
    # Telegram got 429 and held the updates back).
    RATE_LIMIT_WEBHOOK: str = "600/minute"
    # Viewers (read-only bot links) may send messages as well when True.
    VIEWERS_CAN_SEND: bool = False

    OTP_LENGTH: int = 6
    OTP_TTL: int = 60

    MAILER_URL: str
    MAILER_TOKEN: str

    TELEGRAM_API_URL: HttpUrl = HttpUrl("https://api.telegram.org/bot")
    TELEGRAM_API_FILE_URL: HttpUrl = HttpUrl("https://api.telegram.org/file/bot")

    WEBHOOK_REDIRECT_TIMEOUT: float = 10.0
    TELEGRAM_API_REDIRECT_TIMEOUT: float = 10.0

    ATTACH_FRONTEND: bool = False
    FRONTEND_PATH: str = "./static"
    API_PREFIX: str = ""

    model_config = SettingsConfigDict(env_file=".env")


# The values come from the environment; unpacking an empty dict tells mypy not to expect arguments.
settings = Settings(**{})  # noqa: PIE804
