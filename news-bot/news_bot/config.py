"""Настройки из переменных окружения (или файла .env при запуске на своём компьютере)."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def _req(name: str, hint: str) -> str:
    value = _str(name)
    if not value:
        raise SystemExit(f"Не задана переменная {name} — {hint} (см. README)")
    return value


@dataclass(frozen=True)
class Config:
    bot_token: str
    api_id: int
    api_hash: str
    session_key: str  # ключ шифрования сессии; есть только на сервере
    allowed_users: frozenset[int]  # если задано — только эти люди могут подключиться
    data_dir: Path
    # Нейросеть (необязательно): без ключа подборка собирается на сервере без неё
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_max_tokens: int
    # Хостинг: есть публичный адрес — работаем через вебхук, иначе опрашиваем Telegram
    webhook_url: str
    port: int
    # Подборка
    top_n: int
    default_hours: int
    max_lookback_hours: int
    max_posts_per_channel: int
    max_channels: int
    max_input_chars: int
    max_post_chars: int

    @property
    def is_local_llm(self) -> bool:
        return any(h in self.llm_base_url for h in ("localhost", "127.0.0.1", "0.0.0.0"))

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key) or self.is_local_llm


def _session_key(data_dir: Path, hosted: bool) -> str:
    if key := _str("SESSION_KEY"):
        return key
    if hosted:
        log.warning(
            "SESSION_KEY не задан: после каждого перезапуска хостинга придётся входить в аккаунт заново"
        )
        return secrets.token_urlsafe(32)
    # На своём компьютере ключ создаётся один раз и лежит рядом с ботом
    path = data_dir / "secret.key"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


def load_config() -> Config:
    data_dir = Path(_str("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    # Render сам подставляет RENDER_EXTERNAL_URL — адрес сервиса вида https://name.onrender.com
    webhook_url = _str("WEBHOOK_URL", _str("RENDER_EXTERNAL_URL")).rstrip("/")
    return Config(
        bot_token=_req("BOT_TOKEN", "токен бота от @BotFather"),
        api_id=int(_req("TG_API_ID", "получите на my.telegram.org")),
        api_hash=_req("TG_API_HASH", "получите на my.telegram.org"),
        session_key=_session_key(data_dir, hosted=bool(webhook_url)),
        allowed_users=frozenset(int(x) for x in _str("OWNER_IDS").replace(",", " ").split()),
        data_dir=data_dir,
        llm_base_url=_str("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
        llm_api_key=_str("LLM_API_KEY"),
        llm_model=_str("LLM_MODEL", "openrouter/free"),
        llm_max_tokens=_int("LLM_MAX_TOKENS", 6000),
        webhook_url=webhook_url,
        port=_int("PORT", 8080),
        top_n=_int("TOP_N", 7),
        default_hours=_int("DEFAULT_HOURS", 24),
        max_lookback_hours=_int("MAX_LOOKBACK_HOURS", 72),
        max_posts_per_channel=_int("MAX_POSTS_PER_CHANNEL", 30),
        max_channels=_int("MAX_CHANNELS", 100),
        max_input_chars=_int("MAX_INPUT_CHARS", 60000),
        max_post_chars=_int("MAX_POST_CHARS", 1000),
    )
