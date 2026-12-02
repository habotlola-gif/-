"""Общие структуры данных: пост и подборка."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, field_validator


@dataclass
class Post:
    id: int  # порядковый номер в выборке
    channel: str  # внутренний ключ канала (id), наружу не уходит
    channel_title: str
    url: str
    date: datetime
    text: str
    views: int | None = None
    forwards: int = 0
    reactions: int = 0
    comments: int = 0


@dataclass
class Collected:
    posts: list[Post] = field(default_factory=list)
    channels_read: int = 0
    failed: list[str] = field(default_factory=list)


class NewsItem(BaseModel):
    title: str
    summary: str = ""
    why: str = ""
    post_ids: list[int] = []

    @field_validator("post_ids", mode="before")
    @classmethod
    def _ids(cls, value):
        # Слабые модели иногда пишут "5", "#5" или одно число вместо списка
        if not isinstance(value, list):
            value = [value]
        ids = []
        for v in value:
            if isinstance(v, int):
                ids.append(v)
            elif m := re.search(r"\d+", str(v)):
                ids.append(int(m.group()))
        return ids


class Digest(BaseModel):
    overview: str = ""
    items: list[NewsItem] = []
