"""Отбор интересных постов без нейросети: всё считается прямо на сервере.

Что считается интересным:
- у поста заметно больше просмотров, реакций, репостов и комментариев, чем
  обычно в этом канале (с поправкой на то, что свежие посты ещё не успели
  набрать просмотры);
- про это пишут сразу несколько каналов (похожие посты склеиваются в один);
- в посте есть ваши ключевые слова; слова с минусом исключают пост;
- реклама и розыгрыши отбрасываются.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from datetime import datetime, timezone

from .models import Digest, NewsItem, Post

_TOKEN = re.compile(r"[a-zа-я0-9]+")
_URL = re.compile(r"https?://\S+|t\.me/\S+|@\w+")
_STOP = set(
    "это этот эта эти того тоже также только чтобы которые который которая когда сейчас после будет были было "
    "более может могут очень всего свой своих свою себя всех ними него нему неё него сказал заявил сообщил "
    "сообщает пишет время году года день дней лет россии рф that this with from have will about which their "
    "подписаться подпишись канал канала каналу новости новость читать подробнее источник".split()
)
_AD_HARD = re.compile(r"#реклама|\berid\b|на правах рекламы|партн[её]рский материал|#промо\b", re.I)
_AD_SOFT = re.compile(r"промокод|розыгрыш|скидк[аиу]|подписывайтесь|переходите по ссылке|успей(те)? купить", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(_URL.sub(" ", text.lower().replace("ё", "е")))


def _stem(word: str) -> str:
    """Грубая основа слова: «нейросети», «нейросетью» → «нейрос»."""
    return word[:6]


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in _tokens(text) if len(w) >= 4 and w not in _STOP and not w.isdigit()}


# ---------- ключевые слова из интересов ----------


def parse_interests(text: str) -> tuple[list[str], list[str]]:
    """'ии, стартапы, -политика, без крипты' → (['ии', 'стартапы'], ['политика', 'крипты'])."""
    plus, minus = [], []
    for part in re.split(r"[,;\n]+", text):
        part = part.strip().lower()
        if not part:
            continue
        if part[0] in "-−–—!":
            minus.append(part.lstrip("-−–—! ").strip())
        elif m := re.match(r"^(без|кроме|не)\s+(.+)", part):
            minus.append(m[2].strip())
        else:
            plus.append(part.lstrip("+ ").strip())
    return [p for p in plus if p], [m for m in minus if m]


def _word_matcher(word: str):
    word = word.replace("ё", "е")
    if len(word) <= 3:
        return lambda tokens: word in tokens  # «ии», «ес», «ai» — только целое слово
    prefix = word if len(word) == 4 else word[: max(4, min(len(word) - 2, 7))]
    return lambda tokens: any(t.startswith(prefix) for t in tokens)


def _phrase_matcher(phrase: str):
    words = [w for w in _tokens(phrase) if w not in _STOP]
    matchers = [_word_matcher(w) for w in words]
    return lambda tokens: bool(matchers) and all(m(tokens) for m in matchers)


# ---------- склейка постов про одно и то же ----------


_SIMILAR = 0.15  # порог похожести постов (взвешенный по редкости слов), подобран на реальных каналах


def _clusters(posts: list[Post], texts: dict[int, str], popularity: dict[int, float]) -> list[list[Post]]:
    """Склеивает посты про одно и то же.

    Похожесть — доля общих слов, где редкие слова весят больше частых.
    Склейка «вокруг лидера»: самый популярный пост забирает похожих на него,
    поэтому цепочки «A похож на B, B на C» не слепляют всё подряд.
    """
    n = len(posts)
    stems = [_stems(texts[p.id]) for p in posts]
    df: dict[str, int] = defaultdict(int)
    for s in stems:
        for st in s:
            df[st] += 1
    idf = {st: math.log(n / d) for st, d in df.items()}
    weight = [sum(idf[st] for st in s) for s in stems]
    too_common = max(5, n * 0.3)

    index: dict[str, list[int]] = defaultdict(list)
    for i, s in enumerate(stems):
        for st in s:
            if df[st] <= too_common:
                index[st].append(i)

    order = sorted(range(n), key=lambda i: popularity[posts[i].id], reverse=True)
    taken: set[int] = set()
    clusters = []
    for i in order:
        if i in taken:
            continue
        taken.add(i)
        shared: dict[int, float] = defaultdict(float)
        for st in stems[i]:
            if df[st] <= too_common:
                for j in index[st]:
                    if j not in taken:
                        shared[j] += idf[st]
        group = [posts[i]]
        for j, w in shared.items():
            union = weight[i] + weight[j] - w
            if union > 0 and w / union >= _SIMILAR:
                group.append(posts[j])
                taken.add(j)
        clusters.append(group)
    return clusters


def _signatures(posts: list[Post]) -> set[str]:
    """Строки, которые канал ставит почти под каждым постом («Подписаться», ссылки на соцсети)."""
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    totals: dict[str, int] = defaultdict(int)
    for p in posts:
        totals[p.channel] += 1
        for line in {l.strip() for l in p.text.splitlines() if l.strip()}:
            counts[p.channel][line] += 1
    result = set()
    for channel, lines in counts.items():
        if totals[channel] >= 4:
            result |= {l for l, c in lines.items() if c >= max(3, totals[channel] * 0.3)}
    return result


def _clean(text: str, signatures: set[str]) -> str:
    lines = [
        l for l in text.splitlines()
        if l.strip() not in signatures and not (len(l) < 80 and re.search(r"подпис(аться|ывайтесь|ись)", l, re.I))
    ]
    return "\n".join(lines).strip()


# ---------- популярность ----------


_EPS = 0.002  # 0,2% вовлечённости: чтобы каналы без реакций не давали деления на ноль


def _popularity(posts: list[Post], now: datetime) -> tuple[dict[int, float], dict[int, float], dict[int, float]]:
    """Во сколько раз пост популярнее обычного поста своего канала.

    Возвращает (итог, по просмотрам, по реакциям+репостам+комментариям).
    """

    def by_views(p: Post) -> float | None:
        if not p.views:
            return None
        age_hours = max(0.0, (now - p.date).total_seconds() / 3600)
        return p.views / math.sqrt(min(age_hours, 24) + 1)

    def by_engagement(p: Post) -> float | None:
        if not p.views:
            return None
        return (p.reactions + 2 * p.comments + 3 * p.forwards) / p.views

    def relative(metric) -> dict[int, float]:
        values: dict[str, list[float]] = defaultdict(list)
        for p in posts:
            if (v := metric(p)) is not None:
                values[p.channel].append(v)
        medians = {c: statistics.median(v) for c, v in values.items() if len(v) >= 3}
        out = {}
        for p in posts:
            v, median = metric(p), medians.get(p.channel)
            out[p.id] = min((v + _EPS) / (median + _EPS), 10.0) if v is not None and median is not None else 1.0
        return out

    views, engagement = relative(by_views), relative(by_engagement)
    total = {pid: math.sqrt(views[pid] * engagement[pid]) for pid in views}
    return total, views, engagement


# ---------- заголовок и пересказ ----------


def _cut(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    sentences = _SENTENCE_END.split(text[: limit + 1])
    if len(sentences) > 1:
        return " ".join(sentences[:-1]).strip()
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"


def headline_and_summary(text: str) -> tuple[str, str]:
    lines = [l.strip() for l in text.splitlines()]
    # первая строка, где есть хотя бы пара слов (а не только эмодзи или хэштег)
    start = next((i for i, l in enumerate(lines) if len(re.findall(r"[^\W\d_]{2,}", l)) >= 2), 0)
    first = lines[start] if lines else text
    parts = _SENTENCE_END.split(first, maxsplit=1)
    title = _cut(parts[0], 140)
    rest = "\n".join([parts[1] if len(parts) > 1 else ""] + lines[start + 1 :]).strip()
    rest = re.sub(r"(?<![.!?…:;,])\n+", ". ", rest)  # строка без точки в конце — это конец фразы
    return title, _cut(rest, 300)


def _plural_channels(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} канал"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} канала"
    return f"{n} каналов"


# ---------- итоговый отбор ----------


def rank(posts: list[Post], interests: str, top_n: int, now: datetime | None = None) -> Digest:
    now = now or datetime.now(timezone.utc)
    plus, minus = parse_interests(interests)
    plus_m = [(kw, _phrase_matcher(kw)) for kw in plus]
    minus_m = [_phrase_matcher(kw) for kw in minus]
    popularity, rel_views, rel_engagement = _popularity(posts, now)
    signatures = _signatures(posts)
    texts = {p.id: _clean(p.text, signatures) or p.text for p in posts}

    scored = []
    for cluster in _clusters(posts, texts, popularity):
        tokens = set().union(*(_tokens(texts[p.id]) for p in cluster))
        joined = "\n".join(p.text for p in cluster)  # рекламные пометки ищем и в подписях
        if _AD_HARD.search(joined) or any(m(tokens) for m in minus_m):
            continue
        cluster.sort(key=lambda p: (popularity[p.id], len(texts[p.id])), reverse=True)
        best = cluster[0]
        channels = {p.channel for p in cluster}
        pop = popularity[best.id]
        hits = [kw for kw, m in plus_m if m(tokens)]

        score = 1.5 * (len(channels) - 1) + 2.0 * math.log2(max(pop, 0.25)) + 2.5 * min(len(hits), 2)
        if _AD_SOFT.search(joined):
            score -= 3
        if len(texts[best.id]) < 60:
            score -= 1.5

        why = []
        if len(channels) > 1:
            why.append(f"пишут {_plural_channels(len(channels))}")
        if rel_views[best.id] >= 1.5:
            why.append(f"просмотров в {rel_views[best.id]:.1f} раза больше обычного".replace(".", ","))
        if rel_engagement[best.id] >= 1.8:
            why.append(f"реакций и репостов в {rel_engagement[best.id]:.1f} раза больше обычного".replace(".", ","))
        if hits:
            why.append("совпало: " + ", ".join(hits[:3]))
        scored.append((score, best, cluster, "; ".join(why)))

    scored.sort(key=lambda x: x[0], reverse=True)
    # Обычный пост набирает около 0 баллов. Берём только заметно выделяющиеся,
    # а если таких нет — три самых заметных с пометкой, чтобы не прислать пустоту.
    chosen = [x for x in scored if x[0] >= _MIN_SCORE][:top_n]
    overview = ""
    if not chosen and scored:
        chosen = scored[:3]
        overview = "Ничего особенно выдающегося — вот самое заметное"
    items = []
    for score, best, cluster, why in chosen:
        title, summary = headline_and_summary(texts[best.id])
        items.append(NewsItem(title=title, summary=summary, why=why, post_ids=[p.id for p in cluster]))
    return Digest(overview=overview, items=items)


_MIN_SCORE = 0.8
