"""Настройки хранятся прямо в Telegram — в закреплённом сообщении в чате с ботом.

Поэтому серверу не нужен ни диск, ни база данных: бесплатный хостинг может
сколько угодно перезапускать бота, настройки и вход в аккаунт не потеряются.
Ключ входа лежит там только в зашифрованном виде, а ключ шифрования — только
на сервере, так что сам по себе текст сообщения бесполезен.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

log = logging.getLogger(__name__)

MARK = "⚙️ Настройки подборки"
_CHECKED = "Проверено:"
_SESSION = "🔒 Ключ входа (зашифрован):"
_INTERESTS = "Интересы:"
_TIME_FMT = "%Y-%m-%d %H:%M UTC"
MAX_INTERESTS_LEN = 1000


@dataclass
class ChatState:
    interests: str = ""
    last_run: datetime | None = None
    session_enc: str = ""  # зашифрованная сессия Telethon
    message_id: int | None = None  # id закреплённого сообщения с настройками


def render(state: ChatState) -> str:
    checked = state.last_run.strftime(_TIME_FMT) if state.last_run else "ещё не было"
    lines = [
        f"{MARK} — не открепляйте и не удаляйте это сообщение, бот хранит в нём ваши настройки",
        f"{_CHECKED} {checked}",
    ]
    if state.session_enc:
        lines.append(f"{_SESSION} {state.session_enc}")
    lines.append(f"{_INTERESTS}\n{escape(state.interests or '—')}")
    return "\n".join(lines)


def parse(text: str) -> ChatState:
    state = ChatState()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith(_CHECKED):
            try:
                state.last_run = datetime.strptime(line[len(_CHECKED):].strip(), _TIME_FMT).replace(tzinfo=timezone.utc)
            except ValueError:
                state.last_run = None
        elif line.startswith(_SESSION):
            state.session_enc = line[len(_SESSION):].strip()
        elif line.startswith(_INTERESTS):
            interests = "\n".join(lines[i + 1 :]).strip()
            state.interests = "" if interests == "—" else interests
            break
    return state


class ChatStore:
    def __init__(self, bot: Bot):
        self.bot = bot
        self._cache: dict[int, ChatState] = {}

    async def get(self, chat_id: int) -> ChatState:
        if chat_id in self._cache:
            return self._cache[chat_id]
        state = ChatState()
        try:
            chat = await self.bot.get_chat(chat_id)
            pinned = chat.pinned_message
            if (
                pinned is not None
                and pinned.text
                and pinned.text.startswith(MARK)
                and pinned.from_user is not None
                and pinned.from_user.id == self.bot.id
            ):
                state = parse(pinned.text)
                state.message_id = pinned.message_id
        except TelegramAPIError:
            log.exception("Не удалось прочитать настройки чата %s", chat_id)
        self._cache[chat_id] = state
        return state

    async def save(self, chat_id: int, state: ChatState) -> None:
        self._cache[chat_id] = state
        text = render(state)
        if state.message_id:
            try:
                await self.bot.edit_message_text(text, chat_id=chat_id, message_id=state.message_id)
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e).lower():
                    return
                log.info("Сообщение с настройками пропало (%s), создаю новое", e)
        message = await self.bot.send_message(chat_id, text, disable_notification=True)
        state.message_id = message.message_id
        try:
            await self.bot.pin_chat_message(chat_id, message.message_id, disable_notification=True)
        except TelegramAPIError:
            log.exception("Не удалось закрепить сообщение с настройками")
