"""Bot configuration: loading and validating environment variables.

Settings are read from the process environment, with `.env` used as a
fallback source (variables already set in the environment take priority).
All validation errors are collected and reported together on startup.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final, Literal, cast, get_args

from dotenv import load_dotenv

InterviewMode = Literal["text", "voice", "both"]

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
ENV_FILE: Final[Path] = BASE_DIR / ".env"

PLACEHOLDER_TOKEN: Final[str] = "your_bot_token_here"
VALID_LOG_LEVELS: Final[frozenset[str]] = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)
LOG_FORMAT: Final[str] = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
LOG_DATE_FORMAT: Final[str] = "%Y-%m-%d %H:%M:%S"
LOG_MAX_BYTES: Final[int] = 5 * 1024 * 1024
LOG_BACKUP_COUNT: Final[int] = 5
MAX_SLOTS_HARD_LIMIT: Final[int] = 30
MIN_EXPIRY_CHECK_SECONDS: Final[int] = 10


class ConfigError(RuntimeError):
    """Raised when the bot configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable, validated bot settings.

    The Discord token is excluded from `repr` so it never ends up in logs.
    """

    discord_token: str = field(repr=False)
    forum_channel_id: int
    guild_id: int | None
    interview_category_id: int | None
    interview_mode: InterviewMode
    database_path: Path
    log_level: str
    log_file: Path
    tag_open_name: str
    tag_closed_name: str
    default_ttl_days: int
    min_ttl_days: int
    max_ttl_days: int
    min_slots: int
    max_slots: int
    expiry_check_seconds: int


def _read_str(name: str) -> str | None:
    """Return the stripped environment value, or None if it is unset or blank."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _read_int(
    name: str,
    errors: list[str],
    *,
    default: int = 0,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Read an integer variable and append any problem to `errors`.

    The returned value is meaningless when an error was recorded;
    the caller must check `errors` before using it.
    """
    raw = _read_str(name)
    if raw is None:
        if required:
            errors.append(f"{name} is required but not set")
        return default

    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} must be an integer, got {raw!r}")
        return default

    if minimum is not None and value < minimum:
        errors.append(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        errors.append(f"{name} must be <= {maximum}, got {value}")
    return value


def _resolve_path(raw: str) -> Path:
    """Resolve a relative path against the project directory."""
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def load_settings() -> Settings:
    """Load and validate settings from the environment and `.env`.

    Raises:
        ConfigError: If one or more variables are missing or invalid.
            The message lists every problem found in one go.
    """
    load_dotenv(ENV_FILE, override=False)
    errors: list[str] = []

    # Required values
    token = _read_str("DISCORD_TOKEN")
    if token is None:
        errors.append("DISCORD_TOKEN is required but not set")
    elif token == PLACEHOLDER_TOKEN:
        errors.append("DISCORD_TOKEN still contains the placeholder value")

    forum_channel_id = _read_int("FORUM_CHANNEL_ID", errors, required=True, minimum=1)

    # Optional Discord IDs
    guild_id = _read_int("GUILD_ID", errors, minimum=1) if _read_str("GUILD_ID") else None
    interview_category_id = (
        _read_int("INTERVIEW_CATEGORY_ID", errors, minimum=1)
        if _read_str("INTERVIEW_CATEGORY_ID")
        else None
    )

    # Interview mode
    interview_mode_raw = (_read_str("INTERVIEW_MODE") or "both").lower()
    valid_modes: tuple[str, ...] = get_args(InterviewMode)
    if interview_mode_raw not in valid_modes:
        errors.append(
            f"INTERVIEW_MODE must be one of {', '.join(valid_modes)}, "
            f"got {interview_mode_raw!r}"
        )

    # Storage and logging
    database_path = _resolve_path(_read_str("DATABASE_PATH") or "data/bot.db")
    log_file = _resolve_path(_read_str("LOG_FILE") or "data/bot.log")
    log_level = (_read_str("LOG_LEVEL") or "INFO").upper()
    if log_level not in VALID_LOG_LEVELS:
        errors.append(
            f"LOG_LEVEL must be one of {', '.join(sorted(VALID_LOG_LEVELS))}, "
            f"got {log_level!r}"
        )

    # Forum tag names
    tag_open_name = _read_str("TAG_OPEN_NAME") or "Open"
    tag_closed_name = _read_str("TAG_CLOSED_NAME") or "Closed"

    # Project limits
    min_ttl_days = _read_int("MIN_TTL_DAYS", errors, default=7, minimum=1)
    max_ttl_days = _read_int("MAX_TTL_DAYS", errors, default=30, minimum=1)
    default_ttl_days = _read_int("DEFAULT_TTL_DAYS", errors, default=14, minimum=1)
    min_slots = _read_int(
        "MIN_SLOTS", errors, default=1, minimum=1, maximum=MAX_SLOTS_HARD_LIMIT
    )
    max_slots = _read_int(
        "MAX_SLOTS", errors, default=30, minimum=1, maximum=MAX_SLOTS_HARD_LIMIT
    )
    expiry_check_seconds = _read_int(
        "EXPIRY_CHECK_SECONDS",
        errors,
        default=60,
        minimum=MIN_EXPIRY_CHECK_SECONDS,
    )

    # Cross-field checks: only meaningful when the individual values are valid
    if min_ttl_days > max_ttl_days:
        errors.append(
            f"MIN_TTL_DAYS ({min_ttl_days}) must not exceed MAX_TTL_DAYS ({max_ttl_days})"
        )
    if not min_ttl_days <= default_ttl_days <= max_ttl_days:
        errors.append(
            f"DEFAULT_TTL_DAYS ({default_ttl_days}) must be between "
            f"MIN_TTL_DAYS ({min_ttl_days}) and MAX_TTL_DAYS ({max_ttl_days})"
        )
    if min_slots > max_slots:
        errors.append(f"MIN_SLOTS ({min_slots}) must not exceed MAX_SLOTS ({max_slots})")

    if errors or token is None:
        details = "\n  - ".join(errors)
        raise ConfigError(
            f"Invalid configuration (check {ENV_FILE.name} or environment variables):\n"
            f"  - {details}"
        )

    return Settings(
        discord_token=token,
        forum_channel_id=forum_channel_id,
        guild_id=guild_id,
        interview_category_id=interview_category_id,
        interview_mode=cast(InterviewMode, interview_mode_raw),
        database_path=database_path,
        log_level=log_level,
        log_file=log_file,
        tag_open_name=tag_open_name,
        tag_closed_name=tag_closed_name,
        default_ttl_days=default_ttl_days,
        min_ttl_days=min_ttl_days,
        max_ttl_days=max_ttl_days,
        min_slots=min_slots,
        max_slots=max_slots,
        expiry_check_seconds=expiry_check_seconds,
    )


def setup_logging(settings: Settings) -> None:
    """Configure the root logger: console output plus a rotating log file.

    discord.py and aiosqlite are limited to WARNING and above to reduce noise.
    """
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        settings.log_file,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()

    root_logger.setLevel(settings.log_level)
    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)

    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
