"""Telegram-бот: вход в аккаунт, кнопки, подборка интересного из ваших подписок."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, urlparse

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    Update,
)
from aiogram.utils.chat_action import ChatActionSender
from telethon import TelegramClient, errors

from .analyzer import Analyzer, AnalyzerError, select_posts
from .auth import Login, LoginError, SessionCipher, normalize_phone, qr_png
from .collector import Collector, new_client
from .config import Config, load_config
from .formatting import format_digest, hours_label
from .ranker import rank
from .storage import MAX_INTERESTS_LEN, ChatStore

log = logging.getLogger(__name__)

BTN_FIND = "🔥 Найти интересное"
BTN_CHANNELS = "📋 Каналы"
BTN_INTERESTS = "⚙️ Интересы"
BTN_PHONE = "📱 Войти по номеру телефона"
BTN_QR = "🔳 Войти по QR-коду"

PRIVACY_NOTE = (
    "🔐 <b>Что бот видит и куда это уходит</b>\n"
    "• Бот читает только посты каналов, на которые вы подписаны. Личные переписки, "
    "группы, контакты и номер телефона он не открывает и никуда не отправляет.\n"
    "• Ключ входа хранится в закреплённом сообщении в зашифрованном виде, ключ шифрования есть только на сервере.\n"
    "• Отбор постов идёт прямо на сервере, без нейросети: данные никуда не уходят."
)
PRIVACY_NOTE_LLM = (
    "\n• Включена нейросеть: ей уходят только тексты постов, без названий каналов, "
    "@упоминаний, ссылок и чего-либо о вашем аккаунте."
)


class DedupMiddleware(BaseMiddleware):
    """Telegram может прислать одно обновление дважды, пока хостинг просыпается."""

    def __init__(self) -> None:
        self._seen: deque[int] = deque(maxlen=1000)

    async def __call__(self, handler, event: Update, data):
        if event.update_id in self._seen:
            return None
        self._seen.append(event.update_id)
        return await handler(event, data)


class App:
    def __init__(self, cfg: Config, bot: Bot):
        self.cfg = cfg
        self.bot = bot
        self.store = ChatStore(bot)
        self.cipher = SessionCipher(cfg.session_key)
        self.analyzer = Analyzer(cfg) if cfg.llm_enabled else None
        self.btn_day = f"🕐 За {hours_label(cfg.default_hours)}"
        self.owner: int | None = None  # чей аккаунт подключён — только этот человек может пользоваться ботом
        self.client: TelegramClient | None = None
        self.logins: dict[int, Login] = {}
        self.awaiting_interests: set[int] = set()
        self._lock = asyncio.Lock()
        self.webhook_secret = hashlib.sha256(cfg.bot_token.encode()).hexdigest()[:32]

    # ---------- владелец ----------
    # Хостингу без диска негде хранить, чей это бот. Поэтому id владельца хранится
    # в адресе вебхука у самого Telegram (…/webhook?owner=123), а на своём компьютере — в файле.

    def webhook_target(self) -> str:
        url = f"{self.cfg.webhook_url}/webhook"
        return f"{url}?owner={self.owner}" if self.owner else url

    async def load_owner(self) -> None:
        if self.cfg.webhook_url:
            info = await self.bot.get_webhook_info()
            owner = parse_qs(urlparse(info.url or "").query).get("owner")
            self.owner = int(owner[0]) if owner else None
        else:
            path = self.cfg.data_dir / "owner"
            self.owner = int(path.read_text()) if path.exists() else None

    async def set_owner(self, owner: int | None) -> None:
        self.owner = owner
        if self.cfg.webhook_url:
            await self.bot.set_webhook(
                self.webhook_target(), secret_token=self.webhook_secret, allowed_updates=["message"]
            )
        else:
            path = self.cfg.data_dir / "owner"
            if owner:
                path.write_text(str(owner))
            else:
                path.unlink(missing_ok=True)

    def may_use(self, user_id: int) -> bool:
        if self.cfg.allowed_users and user_id not in self.cfg.allowed_users:
            return False
        return self.owner is None or self.owner == user_id

    # ---------- клавиатуры и тексты ----------

    def keyboard(self) -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text=BTN_FIND)],
                [KeyboardButton(text=self.btn_day), KeyboardButton(text=BTN_CHANNELS), KeyboardButton(text=BTN_INTERESTS)],
            ],
            resize_keyboard=True,
            is_persistent=True,
        )

    def login_keyboard(self) -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=BTN_PHONE, request_contact=True)], [KeyboardButton(text=BTN_QR)]],
            resize_keyboard=True,
            is_persistent=True,
        )

    def privacy(self) -> str:
        return PRIVACY_NOTE + (PRIVACY_NOTE_LLM if self.analyzer else "")

    def help_text(self) -> str:
        return (
            "Я читаю каналы, на которые вы подписаны, и по кнопке нахожу самые интересные посты.\n\n"
            f"<b>{BTN_FIND}</b> — новое с прошлого нажатия\n"
            f"<b>{self.btn_day}</b> — всё за последние {hours_label(self.cfg.default_hours)}\n"
            f"<b>{BTN_CHANNELS}</b> — какие каналы я читаю\n"
            f"<b>{BTN_INTERESTS}</b> — что вам интересно, а что нет\n\n"
            "/logout — отключить ваш аккаунт от бота\n\n" + self.privacy()
        )

    def login_text(self) -> str:
        return (
            "Чтобы я видел ваши подписки, подключите свой аккаунт Telegram.\n\n"
            f"<b>{BTN_PHONE}</b> — пришлю код в Telegram, вы перешлёте его мне.\n"
            f"<b>{BTN_QR}</b> — если бот открыт на компьютере: отсканируете код телефоном.\n\n"
            + self.privacy()
        )

    # ---------- аккаунт ----------

    async def ensure_client(self, chat_id: int) -> TelegramClient | None:
        """Подключённый аккаунт: из памяти или из зашифрованного ключа в закреплённом сообщении."""
        async with self._lock:
            if self.client is not None:
                return self.client
            state = await self.store.get(chat_id)
            if not state.session_enc:
                return None
            session = self.cipher.decrypt(state.session_enc)
            client = new_client(self.cfg.api_id, self.cfg.api_hash, session or "")
            if session:
                await client.connect()
                if await client.is_user_authorized():
                    self.client = client
                    return client
                await client.disconnect()
            # ключ не подошёл (сменили SESSION_KEY) или вход отозван в настройках Telegram
            log.warning("Сохранённый вход не работает, нужно войти заново")
            state.session_enc = ""
            await self.store.save(chat_id, state)
            return None

    async def complete_login(self, chat_id: int, login: Login) -> None:
        try:
            session = await login.finish()
        except LoginError as e:
            self.logins.pop(chat_id, None)
            await login.cancel()
            await self.bot.send_message(chat_id, f"😕 {escape(str(e))}", reply_markup=self.login_keyboard())
            return
        self.logins.pop(chat_id, None)
        await login.client.disconnect()  # без log_out: сессия остаётся рабочей
        # Дальше работаем через клиент, который не получает обновлений аккаунта
        client = new_client(self.cfg.api_id, self.cfg.api_hash, session)
        await client.connect()
        self.client = client
        state = await self.store.get(chat_id)
        state.session_enc = self.cipher.encrypt(session)
        await self.store.save(chat_id, state)
        await self.set_owner(chat_id)
        await self.bot.send_message(
            chat_id,
            "✅ Аккаунт подключён! Теперь нажмите «Найти интересное».\n\n"
            "Отключить бота можно командой /logout или в Telegram: Настройки → Устройства.",
            reply_markup=self.keyboard(),
        )

    async def start_phone_login(self, message: Message, phone: str) -> None:
        await self.cancel_login(message.chat.id)
        login = Login(self.cfg.api_id, self.cfg.api_hash, expected_user_id=message.from_user.id)
        self.logins[message.chat.id] = login
        try:
            await login.send_code(phone)
        except LoginError as e:
            await self.cancel_login(message.chat.id)
            await message.answer(f"😕 {escape(str(e))}", reply_markup=self.login_keyboard())
            return
        await message.answer(
            "Telegram прислал вам код входа (в чат «Telegram»).\n\n"
            "Пришлите его мне <b>с пробелами между цифрами</b>, например <code>1 2 3 4 5</code>. "
            "Если отправить код слитно, Telegram решит, что его украли, и отменит.\n\n/cancel — отменить"
        )

    async def start_qr_login(self, message: Message) -> None:
        chat_id = message.chat.id
        await self.cancel_login(chat_id)
        login = Login(self.cfg.api_id, self.cfg.api_hash, expected_user_id=message.from_user.id)
        self.logins[chat_id] = login
        try:
            url = await login.start_qr()
        except LoginError as e:
            await self.cancel_login(chat_id)
            await message.answer(f"😕 {escape(str(e))}")
            return
        login.qr_task = asyncio.create_task(self._qr_loop(chat_id, login, url))

    async def _qr_loop(self, chat_id: int, login: Login, url: str) -> None:
        caption = (
            "Откройте Telegram на телефоне → <b>Настройки → Устройства → Подключить устройство</b> "
            "и наведите камеру на этот код. Код обновляется сам.\n\n/cancel — отменить"
        )
        photo = None
        try:
            for _ in range(8):  # около 4 минут
                new_photo = await self.bot.send_photo(chat_id, BufferedInputFile(qr_png(url), "qr.png"), caption=caption)
                if photo:
                    await self._delete(chat_id, photo.message_id)
                photo = new_photo
                result = await login.wait_qr()
                if result is None:
                    url = await login.recreate_qr()
                    continue
                await self._delete(chat_id, photo.message_id)
                if result is False:
                    await self.bot.send_message(chat_id, "🔑 У вас включена двухэтапная проверка. Пришлите пароль от неё — я сразу удалю сообщение.")
                    return
                await self.complete_login(chat_id, login)
                return
            await self._delete(chat_id, photo.message_id)
            await self.cancel_login(chat_id)
            await self.bot.send_message(chat_id, "Время вышло. Нажмите «Войти по QR-коду» ещё раз.", reply_markup=self.login_keyboard())
        except asyncio.CancelledError:
            if photo:
                await self._delete(chat_id, photo.message_id)
            raise
        except LoginError as e:
            await self.cancel_login(chat_id)
            await self.bot.send_message(chat_id, f"😕 {escape(str(e))}", reply_markup=self.login_keyboard())

    async def handle_login_input(self, message: Message, login: Login) -> None:
        chat_id = message.chat.id
        secret = login.stage == "password"
        if secret:
            await self._delete(chat_id, message.message_id)  # пароль не должен оставаться в чате
        try:
            if login.stage == "code":
                done = await login.submit_code(message.text)
                await self._delete(chat_id, message.message_id)
                if not done:
                    await message.answer("🔑 У вас включена двухэтапная проверка. Пришлите пароль от неё — я сразу удалю сообщение.")
                    return
            elif login.stage == "password":
                await login.submit_password(message.text)
            else:
                await message.answer("Отсканируйте QR-код выше или нажмите /cancel")
                return
        except LoginError as e:
            await message.answer(f"😕 {escape(str(e))}")
            if not login.stage:  # код протух — вход нужно начинать заново
                await self.cancel_login(chat_id)
                await message.answer("Начните вход заново 👇", reply_markup=self.login_keyboard())
            return
        await self.complete_login(chat_id, login)

    async def cancel_login(self, chat_id: int) -> None:
        if login := self.logins.pop(chat_id, None):
            await login.cancel()

    async def logout(self, message: Message) -> None:
        chat_id = message.chat.id
        client = await self.ensure_client(chat_id)
        if client is not None:
            try:
                await client.log_out()  # сессия удаляется и в Telegram
            except Exception:
                log.exception("Не удалось завершить сессию")
        self.client = None
        state = await self.store.get(chat_id)
        state.session_enc = ""
        await self.store.save(chat_id, state)
        await self.set_owner(None)
        await message.answer("Аккаунт отключён, ключ входа удалён.", reply_markup=self.login_keyboard())

    async def _delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self.bot.delete_message(chat_id, message_id)
        except TelegramAPIError:
            pass

    # ---------- подборка ----------

    async def show_channels(self, message: Message) -> None:
        client = await self.ensure_client(message.chat.id)
        if client is None:
            await message.answer(self.login_text(), reply_markup=self.login_keyboard())
            return
        channels = await Collector(client, self.cfg.max_channels, self.cfg.max_posts_per_channel).subscribed_channels()
        if not channels:
            await message.answer("Вы не подписаны ни на один канал 🤷")
            return
        names = "\n".join(f"• {escape(c.title)}" for c in channels[:60])
        more = f"\n…и ещё {len(channels) - 60}" if len(channels) > 60 else ""
        limit = f"\n\nЧитаю не больше {self.cfg.max_channels} самых свежих каналов." if len(channels) >= self.cfg.max_channels else ""
        await message.answer(f"📋 Читаю {len(channels)} каналов из ваших подписок:\n{names}{more}{limit}")

    async def run_digest(self, message: Message, *, since_last: bool) -> None:
        chat_id = message.chat.id
        client = await self.ensure_client(chat_id)
        if client is None:
            await message.answer(self.login_text(), reply_markup=self.login_keyboard())
            return
        if self._digest_running:
            await message.answer("Уже ищу, подождите немного ⏳")
            return
        self._digest_running = True
        try:
            await self._run_digest(message, client, since_last=since_last)
        finally:
            self._digest_running = False

    _digest_running = False

    async def _run_digest(self, message: Message, client: TelegramClient, *, since_last: bool) -> None:
        cfg, chat_id = self.cfg, message.chat.id
        state = await self.store.get(chat_id)
        started = datetime.now(timezone.utc)
        if since_last and state.last_run:
            since = max(state.last_run, started - timedelta(hours=cfg.max_lookback_hours))
            period = f"с прошлого раза (за {hours_label((started - since).total_seconds() / 3600)})"
        else:
            since = started - timedelta(hours=cfg.default_hours)
            period = f"за {hours_label(cfg.default_hours)}"

        status = await message.answer("⏳ Читаю ваши каналы…")
        try:
            collector = Collector(client, cfg.max_channels, cfg.max_posts_per_channel)
            collected = await collector.collect(since)
        except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError,
                errors.UserDeactivatedError, errors.UserDeactivatedBanError):
            self.client = None
            state.session_enc = ""
            await self.store.save(chat_id, state)
            await status.edit_text("Вход в аккаунт отозван. Подключите аккаунт заново 👇")
            await message.answer(self.login_text(), reply_markup=self.login_keyboard())
            return
        except Exception:
            log.exception("Ошибка чтения каналов")
            await status.edit_text("Не получилось прочитать каналы — подробности в логе бота")
            return

        failed_note = ""
        if collected.failed:
            failed_note = "⚠️ Не удалось прочитать: " + ", ".join(escape(f) for f in collected.failed[:10])

        if not collected.posts:
            text = f"За период {period} новых постов нет."
            await status.edit_text(f"{text}\n\n{failed_note}" if failed_note else text)
            if since_last:
                state.last_run = started
                await self.store.save(chat_id, state)
            return

        digest, posts, skipped, method = None, collected.posts, 0, ""
        if self.analyzer is not None:
            selection = select_posts(collected.posts, cfg.max_input_chars, cfg.max_post_chars)
            await status.edit_text(f"🧠 Нейросеть выбирает интересное из {len(selection.posts)} постов…")
            try:
                async with ChatActionSender.typing(bot=self.bot, chat_id=chat_id):
                    analysis = await self.analyzer.analyze(selection.posts, state.interests)
                digest, posts, skipped = analysis.digest, selection.posts, selection.skipped
                method = f"Отобрала нейросеть {escape(analysis.model)} — она видела только тексты постов"
            except AnalyzerError as e:
                method = f"⚠️ Нейросеть недоступна ({escape(str(e))}), подборка собрана без неё"
            except Exception:
                log.exception("Ошибка нейросети")
                method = "⚠️ Нейросеть не ответила, подборка собрана без неё"
        if digest is None:
            await status.edit_text(f"🔎 Выбираю интересное из {len(posts)} постов…")
            digest = await asyncio.to_thread(rank, posts, state.interests, cfg.top_n)
            method = method or "Отобрано на сервере, без нейросети: по просмотрам, реакциям, репостам и вашим словам"

        seen = f"Просмотрено {len(posts)} постов из {collected.channels_read} каналов"
        if skipped:
            seen += f" (ещё {skipped} менее популярных не влезли в лимит нейросети)"
        header = f"🔥 <b>Интересное {period}</b>\n<i>{seen}</i>"
        footer = "\n".join(filter(None, [failed_note, f"<i>{method}</i>"]))
        await status.delete()
        for chunk in format_digest(digest, posts, header, footer):
            await message.answer(chunk, reply_markup=self.keyboard())
        if since_last:
            state.last_run = started
            await self.store.save(chat_id, state)

    async def ask_interests(self, message: Message) -> None:
        state = await self.store.get(message.chat.id)
        self.awaiting_interests.add(message.chat.id)
        current = escape(state.interests) if state.interests else "пока не заданы — показываю самое популярное"
        await message.answer(
            f"⚙️ Сейчас: <blockquote>{current}</blockquote>\n\n"
            "Пришлите через запятую, что вам интересно, а с минусом — что не показывать. Например:\n"
            "<code>ИИ, стартапы, космос, рецепты, -политика, -крипта</code>\n\n"
            "/cancel — оставить как есть"
        )

    async def save_interests(self, message: Message) -> None:
        self.awaiting_interests.discard(message.chat.id)
        state = await self.store.get(message.chat.id)
        state.interests = message.text.strip()[:MAX_INTERESTS_LEN]
        await self.store.save(message.chat.id, state)
        await message.answer("✅ Запомнил. Нажмите «Найти интересное», чтобы проверить.", reply_markup=self.keyboard())


def build_router(app: App) -> Router:
    router = Router(name="main")
    router.message.filter(F.chat.type == "private")  # бот работает только в личном чате

    @router.message(F.from_user.func(lambda u: not app.may_use(u.id)))
    async def stranger(message: Message) -> None:
        await message.answer("Это личный бот 🙂")

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def start(message: Message) -> None:
        app.awaiting_interests.discard(message.chat.id)
        if await app.ensure_client(message.chat.id):
            await message.answer(app.help_text(), reply_markup=app.keyboard())
        else:
            await message.answer(app.login_text(), reply_markup=app.login_keyboard())

    @router.message(Command("cancel"))
    async def cancel(message: Message) -> None:
        app.awaiting_interests.discard(message.chat.id)
        await app.cancel_login(message.chat.id)
        logged_in = app.client is not None
        await message.answer("Отменено", reply_markup=app.keyboard() if logged_in else app.login_keyboard())

    @router.message(Command("logout"))
    async def logout(message: Message) -> None:
        await app.logout(message)

    @router.message(F.contact)
    async def contact(message: Message) -> None:
        if message.contact.user_id != message.from_user.id:
            await message.answer("Нужен ваш собственный номер — нажмите кнопку «Войти по номеру телефона».")
            return
        await app.start_phone_login(message, normalize_phone(message.contact.phone_number) or message.contact.phone_number)

    @router.message(F.text)
    async def text(message: Message) -> None:
        chat_id, value = message.chat.id, message.text.strip()
        if value == BTN_QR:
            await app.start_qr_login(message)
        elif value == BTN_FIND:
            await app.run_digest(message, since_last=True)
        elif value == app.btn_day:
            await app.run_digest(message, since_last=False)
        elif value == BTN_CHANNELS:
            await app.show_channels(message)
        elif value == BTN_INTERESTS:
            await app.ask_interests(message)
        elif login := app.logins.get(chat_id):
            await app.handle_login_input(message, login)
        elif chat_id in app.awaiting_interests:
            await app.save_interests(message)
        elif app.client is None and re.fullmatch(r"\+?[\d\s()-]{10,20}", value) and (phone := normalize_phone(value)):
            await app.start_phone_login(message, phone)
        elif app.client is None:
            await message.answer(app.login_text(), reply_markup=app.login_keyboard())
        else:
            await message.answer("Нажмите кнопку внизу 👇 или /help", reply_markup=app.keyboard())

    return router


async def _on_startup(app: App) -> None:
    cfg = app.cfg
    await app.load_owner()
    await app.bot.set_my_commands(
        [
            BotCommand(command="start", description="Кнопки и помощь"),
            BotCommand(command="logout", description="Отключить аккаунт"),
            BotCommand(command="cancel", description="Отменить"),
        ]
    )
    if cfg.webhook_url:
        await app.set_owner(app.owner)  # заодно регистрирует вебхук
    else:
        await app.bot.delete_webhook()
    log.info(
        "Бот запущен (%s). Нейросеть: %s",
        "вебхук" if cfg.webhook_url else "опрос",
        cfg.llm_model if app.analyzer else "выключена",
    )


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    app = App(cfg, bot)
    dp = Dispatcher()
    dp.update.outer_middleware(DedupMiddleware())
    dp.include_router(build_router(app))
    await _on_startup(app)

    try:
        if cfg.webhook_url:
            await _serve_webhook(app, dp)
        else:
            await dp.start_polling(bot, allowed_updates=["message"])
    finally:
        if app.client is not None:
            await app.client.disconnect()
        await bot.session.close()


async def _serve_webhook(app: App, dp: Dispatcher) -> None:
    from aiohttp import web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    web_app = web.Application()
    SimpleRequestHandler(dispatcher=dp, bot=app.bot, secret_token=app.webhook_secret).register(web_app, path="/webhook")
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", app.cfg.port).start()
    log.info("Жду обновления на порту %s", app.cfg.port)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def main() -> None:
    asyncio.run(run())
