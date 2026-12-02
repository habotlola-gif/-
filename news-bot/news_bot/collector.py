"""Чтение подписок через ваш аккаунт Telegram (Telethon).

Обычный бот не может читать чужие каналы, поэтому каналы читаются от имени
вашего аккаунта. Читаются только каналы (не чаты, не личные переписки, не
группы) и только их посты — больше бот ничего в аккаунте не трогает.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import Channel

from .models import Collected, Post

log = logging.getLogger(__name__)


def channel_username(entity: Channel) -> str | None:
    if entity.username:
        return entity.username
    for u in getattr(entity, "usernames", None) or []:
        if u.active:
            return u.username
    return None


def post_url(entity: Channel, msg_id: int) -> str:
    name = channel_username(entity)
    return f"https://t.me/{name}/{msg_id}" if name else f"https://t.me/c/{entity.id}/{msg_id}"


def new_client(api_id: int, api_hash: str, session: str = "", *, receive_updates: bool = False) -> TelegramClient:
    # receive_updates=False: бот не слушает ваши входящие сообщения, только читает каналы по кнопке.
    # Включается лишь на время входа по QR-коду — иначе не узнать, что код отсканировали.
    return TelegramClient(StringSession(session), api_id, api_hash, receive_updates=receive_updates)


class Collector:
    def __init__(self, client: TelegramClient, max_channels: int, max_posts_per_channel: int):
        self.client = client
        self.max_channels = max_channels
        self.max_posts = max_posts_per_channel

    async def subscribed_channels(self) -> list[Channel]:
        channels: list[Channel] = []
        async for dialog in self.client.iter_dialogs():
            entity = dialog.entity
            if isinstance(entity, Channel) and entity.broadcast:  # только каналы, без групп
                channels.append(entity)
                if len(channels) >= self.max_channels:
                    break
        return channels

    async def collect(self, since: datetime) -> Collected:
        """Посты новее `since` (UTC) из каналов, на которые вы подписаны."""
        entities = await self.subscribed_channels()
        sem = asyncio.Semaphore(4)  # не дёргаем Telegram слишком часто

        async def read(entity: Channel) -> list[Post] | None:
            async with sem:
                try:
                    out = []
                    async for msg in self.client.iter_messages(entity, limit=self.max_posts):
                        if msg.date < since:
                            break
                        text = (msg.message or "").strip()
                        if not text:  # фото без подписи, служебные сообщения
                            continue
                        reactions = sum(r.count for r in msg.reactions.results) if msg.reactions else 0
                        out.append(
                            Post(
                                id=0,
                                channel=str(entity.id),
                                channel_title=entity.title,
                                url=post_url(entity, msg.id),
                                date=msg.date,
                                text=text,
                                views=msg.views,
                                forwards=msg.forwards or 0,
                                reactions=reactions,
                                comments=msg.replies.replies if msg.replies else 0,
                            )
                        )
                    return out
                except Exception:
                    log.exception("Не удалось прочитать канал %s", entity.id)
                    return None

        result = Collected()
        batches = await asyncio.gather(*(read(e) for e in entities))
        for entity, batch in zip(entities, batches):
            if batch is None:
                result.failed.append(entity.title)
            else:
                result.channels_read += 1
                result.posts.extend(batch)

        result.posts.sort(key=lambda p: p.date)
        for i, post in enumerate(result.posts, 1):
            post.id = i
        return result
