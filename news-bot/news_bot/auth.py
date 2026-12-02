"""Вход в ваш аккаунт Telegram прямо из чата с ботом: по номеру телефона или по QR-коду.

Подключить можно только тот аккаунт, с которого вы пишете боту, — так через бота
нельзя войти в чужой аккаунт. Ключ входа (сессия) хранится зашифрованным.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import re

import segno
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, errors

from .collector import new_client

log = logging.getLogger(__name__)


class LoginError(Exception):
    """Ошибка входа, текст которой можно показать пользователю."""


def normalize_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    if not 10 <= len(digits) <= 15:
        return None
    if len(digits) == 11 and digits.startswith("8"):  # российский формат 8…
        digits = "7" + digits[1:]
    return "+" + digits


def qr_png(url: str) -> bytes:
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=8, border=3)
    return buf.getvalue()


class Login:
    """Один незавершённый вход. stage: 'code' | 'password' | 'qr'."""

    def __init__(self, api_id: int, api_hash: str, expected_user_id: int):
        self.client: TelegramClient = new_client(api_id, api_hash, receive_updates=True)
        self.expected_user_id = expected_user_id
        self.stage = ""
        self._phone = ""
        self._code_hash = ""
        self._qr = None
        self.qr_task: asyncio.Task | None = None

    async def _call(self, coro):
        try:
            return await coro
        except errors.FloodWaitError as e:
            raise LoginError(f"Telegram просит подождать {e.seconds} с и попробовать снова") from e
        except errors.RPCError as e:
            log.warning("Ошибка входа: %s", e)
            raise LoginError(f"Telegram отказал: {e.message}") from e

    # --- по номеру телефона ---

    async def send_code(self, phone: str) -> None:
        await self.client.connect()
        try:
            sent = await self._call(self.client.send_code_request(phone))
        except LoginError as e:
            if isinstance(e.__cause__, errors.PhoneNumberInvalidError):
                raise LoginError("Telegram не узнал этот номер. Пришлите его в формате +79991234567") from e
            raise
        self._phone, self._code_hash, self.stage = phone, sent.phone_code_hash, "code"

    async def submit_code(self, text: str) -> bool:
        """True — вход завершён; False — нужен пароль двухэтапной проверки."""
        code = re.sub(r"\D", "", text)
        try:
            await self.client.sign_in(phone=self._phone, code=code, phone_code_hash=self._code_hash)
        except errors.SessionPasswordNeededError:
            self.stage = "password"
            return False
        except errors.PhoneCodeInvalidError as e:
            raise LoginError("Код неверный. Пришлите его ещё раз, цифры через пробел") from e
        except errors.PhoneCodeExpiredError as e:
            self.stage = ""
            raise LoginError(
                "Код устарел. Если вы отправили его без пробелов, Telegram мог отменить его "
                "для защиты аккаунта. Начните вход заново и пришлите код как 1 2 3 4 5"
            ) from e
        except errors.RPCError as e:
            raise LoginError(f"Telegram отказал: {e.message}") from e
        return True

    async def submit_password(self, password: str) -> None:
        try:
            await self.client.sign_in(password=password)
        except errors.PasswordHashInvalidError as e:
            raise LoginError("Пароль неверный, попробуйте ещё раз") from e
        except errors.RPCError as e:
            raise LoginError(f"Telegram отказал: {e.message}") from e

    # --- по QR-коду ---

    async def start_qr(self) -> str:
        await self.client.connect()
        self._qr = await self._call(self.client.qr_login())
        self.stage = "qr"
        return self._qr.url

    async def wait_qr(self) -> bool | None:
        """True — вход завершён; False — нужен пароль; None — код истёк (нужен новый)."""
        try:
            await self._qr.wait()
            return True
        except asyncio.TimeoutError:
            return None
        except errors.SessionPasswordNeededError:
            self.stage = "password"
            return False

    async def recreate_qr(self) -> str:
        await self._call(self._qr.recreate())
        return self._qr.url

    # --- завершение ---

    async def finish(self) -> str:
        """Проверяет, что вошли в свой аккаунт, и возвращает строку сессии."""
        me = await self.client.get_me()
        if me is None or me.id != self.expected_user_id:
            await self.client.log_out()
            raise LoginError("Можно подключить только свой аккаунт — тот, с которого вы пишете боту")
        self.stage = "done"
        return self.client.session.save()

    async def cancel(self) -> None:
        if self.qr_task and not self.qr_task.done():
            self.qr_task.cancel()
        await self.client.disconnect()


class SessionCipher:
    """Шифрует сессию ключом, который есть только на сервере (SESSION_KEY)."""

    def __init__(self, secret: str):
        key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        self._fernet = Fernet(key)

    def encrypt(self, session: str) -> str:
        return self._fernet.encrypt(session.encode()).decode()

    def decrypt(self, token: str) -> str | None:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError):
            return None
