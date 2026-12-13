"""Application configuration and local data path definitions.

All credentials, OAuth tokens, PDF passwords, SQLite database, and downloaded
attachments stay strictly local inside ``data/`` and ``.env``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or "").strip() or default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    return raw.lower() in {"1", "true", "yes", "on", "y"} if raw else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def parse_password_list(raw: str) -> list[str]:
    r"""Split a comma-separated password list (supports ``\,`` escapes), de-duplicated in order."""
    parts = (p.replace("\\,", ",").strip() for p in re.split(r"(?<!\\),", raw))
    return list(dict.fromkeys(p for p in parts if p))


@dataclass(frozen=True)
class AppConfig:
    """Immutable bootstrap configuration loaded from ``.env``."""

    data_dir: Path
    db_path: Path
    attachments_dir: Path
    extracted_dir: Path
    tokens_dir: Path
    temp_dir: Path

    web_host: str
    web_port: int

    ollama_base_url: str
    ollama_model: str
    ollama_api_key: str
    ollama_timeout: float
    llm_max_input_chars: int

    ocr_backend: str
    ocr_dpi: int
    ocr_language: str | None

    default_lookback_days: int
    default_unread_only: bool
    default_max_emails: int

    seed_pdf_passwords: list[str] = field(default_factory=list)
    seed_fetch_method: str = "imap"
    seed_imap_host: str = "imap.gmail.com"
    seed_imap_port: int = 993
    seed_imap_user: str = ""
    seed_imap_password: str = ""
    seed_imap_folder: str = "INBOX"
    seed_gmail_credentials_file: str = "./credentials.json"
    seed_gmail_token_file: str = "./token.json"

    log_level: str = "INFO"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.attachments_dir, self.extracted_dir, self.tokens_dir, self.temp_dir):
            d.mkdir(parents=True, exist_ok=True)


def load_config(env_file: Path | None = None) -> AppConfig:
    """Load configuration from ``.env`` (if present) and environment variables."""
    target = env_file or BASE_DIR / ".env"
    load_dotenv(dotenv_path=target if target.exists() else None, override=False)

    data_dir = Path(_env("DATA_DIR", "./data")).expanduser()
    data_dir = (data_dir if data_dir.is_absolute() else BASE_DIR / data_dir).resolve()

    return AppConfig(
        data_dir=data_dir,
        db_path=data_dir / "mailpulse.db",
        attachments_dir=data_dir / "attachments",
        extracted_dir=data_dir / "extracted",
        tokens_dir=data_dir / "tokens",
        temp_dir=data_dir / ".tmp",
        web_host=_env("WEB_HOST", "127.0.0.1"),
        web_port=_env_int("WEB_PORT", 8765),
        ollama_base_url=_env("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
        ollama_model=_env("OLLAMA_MODEL", "qwen2.5"),
        ollama_api_key=_env("OLLAMA_API_KEY", "ollama"),
        ollama_timeout=float(_env_int("OLLAMA_TIMEOUT", 180)),
        llm_max_input_chars=_env_int("LLM_MAX_INPUT_CHARS", 12000),
        ocr_backend=_env("OCR_BACKEND", "ocria-nano").lower(),
        ocr_dpi=_env_int("OCR_DPI", 300),
        ocr_language=_env("OCR_LANGUAGE") or None,
        default_lookback_days=_env_int("SCAN_LOOKBACK_DAYS", 14),
        default_unread_only=_env_bool("SCAN_UNREAD_ONLY"),
        default_max_emails=_env_int("SCAN_MAX_EMAILS_PER_ACCOUNT", 40),
        seed_pdf_passwords=parse_password_list(_env("PDF_PASSWORDS")),
        seed_fetch_method=_env("FETCH_METHOD", "imap").lower(),
        seed_imap_host=_env("IMAP_HOST", "imap.gmail.com"),
        seed_imap_port=_env_int("IMAP_PORT", 993),
        seed_imap_user=_env("IMAP_USER"),
        seed_imap_password=_env("IMAP_PASSWORD"),
        seed_imap_folder=_env("IMAP_FOLDER", "INBOX"),
        seed_gmail_credentials_file=_env("GMAIL_CREDENTIALS_FILE", "./credentials.json"),
        seed_gmail_token_file=_env("GMAIL_TOKEN_FILE", "./token.json"),
        log_level=_env("LOG_LEVEL", "INFO").upper(),
    )
