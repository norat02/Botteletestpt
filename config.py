from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv


class ConfigurationError(ValueError):
    """Raised when required environment configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    mongodb_uri: str
    mongodb_database: str
    bot_name: str
    bot_language: str
    owner_id: int | None
    verification_enabled: bool
    verification_hours: int
    warning_limit: int
    verification_grace_seconds: int
    port: int
    webhook_url: str | None
    webhook_secret: str | None
    webhook_path: str
    scheduler_interval_seconds: int
    log_level: str
    command_rate_limit: int = 6            # lệnh tối đa mỗi cửa sổ cho mỗi người (0 = tắt giới hạn lệnh)
    command_rate_window_seconds: int = 10
    callback_rate_limit: int = 15          # lần bấm nút tối đa mỗi cửa sổ (0 = tắt)
    antiraid_enabled: bool = True          # phát hiện raid: nhiều người vào cùng lúc
    antiraid_threshold: int = 8            # số người vào trong cửa sổ để coi là raid
    antiraid_window_seconds: int = 60
    antiraid_lockdown_minutes: int = 30    # thời gian bật chế độ bảo vệ sau khi phát hiện
    antiraid_verification_minutes: int = 20  # hạn xác minh rút gọn khi đang bảo vệ
    suspicion_enabled: bool = True         # gắn cờ tài khoản đáng ngờ khi vào nhóm
    telegram_api_id: int = 0               # MTProto (my.telegram.org): cần để đọc đủ danh sách thành viên
    telegram_api_hash: str = ""
    data_encryption_key: str = ""

    def group_defaults(self) -> dict:
        return {"verification_enabled": self.verification_enabled,
                "verification_hours": self.verification_hours,
                "warning_limit": self.warning_limit,
                "moderators": [], "other_settings": {}}


def build_webhook_url(base_url: str, webhook_path: str) -> str:
    """Join a validated HTTPS base URL and application route without query/fragment corruption."""
    parsed = urlsplit(base_url)
    path = f"{parsed.path.rstrip('/')}/{webhook_path.lstrip('/')}"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} phải là true/false.")


def _integer(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    try:
        value = default if raw is None or raw.strip() == "" else int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} phải là số nguyên.") from exc
    if not minimum <= value <= maximum:
        raise ConfigurationError(f"{name} phải nằm trong khoảng {minimum}–{maximum}.")
    return value


def _load_env_files(env_file: str | Path | None) -> list[Path]:
    """Đọc .env nếu có, nhưng biến ENV hiện có luôn ưu tiên."""
    checked: list[Path] = []
    candidates: list[Path] = []
    if env_file is not None:
        candidates.append(Path(env_file))
    # Trên Wispbyte, thư mục làm việc có thể khác thư mục chứa mã nguồn.
    source_env = Path(__file__).resolve().parent / ".env"
    if source_env not in candidates:
        candidates.append(source_env)
    for candidate in candidates:
        if candidate.exists():
            load_dotenv(dotenv_path=candidate, override=False)
            checked.append(candidate)
    return checked


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load and validate settings. Existing process environment takes precedence."""
    _checked_env_files = _load_env_files(env_file)

    token = os.getenv("BOT_TOKEN", "").strip()
    mongo_uri = os.getenv("MONGODB_URI", "").strip()
    missing = [name for name, value in (("BOT_TOKEN", token), ("MONGODB_URI", mongo_uri)) if not value]
    if missing:
        raise ConfigurationError("Thiếu biến cấu hình bắt buộc: " + ", ".join(missing))

    owner_raw = os.getenv("OWNER_ID", "").strip()
    try:
        owner_id = int(owner_raw) if owner_raw else None
    except ValueError as exc:
        raise ConfigurationError("OWNER_ID phải là Telegram user ID dạng số.") from exc
    if owner_id is not None and owner_id <= 0:
        raise ConfigurationError("OWNER_ID phải là Telegram user ID dương.")

    raw_key = os.getenv("DATA_ENCRYPTION_KEY", "")
    # Cho phép người dùng dán key có khoảng trắng hoặc dấu ngoặc kép từ panel/env.
    encryption_key = raw_key.strip().strip('"').strip("'").replace(" ", "").replace("\n", "").replace("\r", "")
    if not encryption_key:
        env_hint = ", ".join(str(path) for path in _checked_env_files) or "không có tệp .env"
        raise ConfigurationError(
            "Thiếu DATA_ENCRYPTION_KEY (32 byte, mã base64). "
            f"Đã kiểm tra biến ENV và các tệp .env ({env_hint})."
        )
    try:
        decoded_key = base64.b64decode(encryption_key, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConfigurationError("DATA_ENCRYPTION_KEY không hợp lệ: cần 32 byte mã base64.") from exc
    if len(decoded_key) != 32:
        raise ConfigurationError("DATA_ENCRYPTION_KEY không hợp lệ: cần 32 byte mã base64.")

    webhook_url = os.getenv("WEBHOOK_URL", "").strip() or None
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip() or None
    raw_webhook_path = os.getenv("WEBHOOK_PATH", "telegram/webhook").strip()
    if (not raw_webhook_path or "?" in raw_webhook_path or "#" in raw_webhook_path
            or any(ch.isspace() for ch in raw_webhook_path)):
        raise ConfigurationError("WEBHOOK_PATH phải là đường dẫn, không có query, fragment hoặc khoảng trắng.")
    webhook_path = "/" + raw_webhook_path.strip("/")
    if webhook_path == "/":
        raise ConfigurationError("WEBHOOK_PATH không được để trống.")
    if webhook_url:
        try:
            parsed = urlsplit(webhook_url)
            valid_host = bool(parsed.hostname)
            parsed.port  # Force validation of malformed ports.
        except ValueError as exc:
            raise ConfigurationError("WEBHOOK_URL không hợp lệ.") from exc
        if (parsed.scheme.lower() != "https" or not valid_host or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None):
            raise ConfigurationError("WEBHOOK_URL phải là URL HTTPS công khai đã được xác nhận.")
        if not webhook_secret:
            raise ConfigurationError("WEBHOOK_SECRET là bắt buộc khi bật webhook.")
        if not (32 <= len(webhook_secret) <= 256) or any(
            ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for ch in webhook_secret
        ):
            raise ConfigurationError(
                "WEBHOOK_SECRET phải dài 32–256 ký tự và chỉ gồm chữ, số, dấu gạch dưới hoặc gạch ngang."
            )

    return Settings(
        bot_token=token,
        mongodb_uri=mongo_uri,
        mongodb_database=os.getenv("MONGODB_DATABASE", "check_showbot").strip() or "check_showbot",
        bot_name=os.getenv("BOT_NAME", "tutienbotpttsh").strip() or "tutienbotpttsh",
        bot_language=os.getenv("BOT_LANGUAGE", "vi").strip() or "vi",
        owner_id=owner_id,
        verification_enabled=_boolean("VERIFICATION_ENABLED", True),
        verification_hours=_integer("VERIFICATION_HOURS", 24, 1, 168),
        warning_limit=_integer("WARNING_LIMIT", 3, 1, 100),
        verification_grace_seconds=_integer("VERIFICATION_GRACE_SECONDS", 60, 0, 600),
        port=_integer("PORT", 10000, 1, 65535),
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
        webhook_path=webhook_path,
        scheduler_interval_seconds=_integer("SCHEDULER_INTERVAL_SECONDS", 30, 5, 3600),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        command_rate_limit=_integer("COMMAND_RATE_LIMIT", 6, 0, 100),
        command_rate_window_seconds=_integer("COMMAND_RATE_WINDOW_SECONDS", 10, 1, 300),
        callback_rate_limit=_integer("CALLBACK_RATE_LIMIT", 15, 0, 200),
        antiraid_enabled=_boolean("ANTIRAID_ENABLED", True),
        antiraid_threshold=_integer("ANTIRAID_THRESHOLD", 8, 2, 100),
        antiraid_window_seconds=_integer("ANTIRAID_WINDOW_SECONDS", 60, 10, 600),
        antiraid_lockdown_minutes=_integer("ANTIRAID_LOCKDOWN_MINUTES", 30, 1, 1440),
        antiraid_verification_minutes=_integer("ANTIRAID_VERIFICATION_MINUTES", 20, 1, 1440),
        suspicion_enabled=_boolean("SUSPICION_ENABLED", True),
        telegram_api_id=_integer("TELEGRAM_API_ID", 0, 0, 2**31 - 1),
        telegram_api_hash=os.getenv("TELEGRAM_API_HASH", "").strip(),
        data_encryption_key=encryption_key,
    )
