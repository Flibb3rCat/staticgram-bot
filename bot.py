# bot.py
import asyncio
import logging
import os
import time
import re
import random
import html
import math
import shutil
import socket
import platform
import datetime
from collections import OrderedDict

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (
    ErrorEvent, FSInputFile, InlineKeyboardMarkup, LabeledPrice, PreCheckoutQuery,
    ReactionTypeEmoji,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import db

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("staticgram_bot")

TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    log.warning("BOT_TOKEN не задан — используется заглушка. Укажи токен в переменной окружения BOT_TOKEN.")
    TOKEN = "0:EMPTY_TOKEN"

API_BASE = os.getenv("STATICGRAM_API_BASE", "https://api.staticgram.top").strip()

session = AiohttpSession(api=TelegramAPIServer.from_base(API_BASE))
bot = Bot(token=TOKEN, session=session)


def _fsm_key(key: StorageKey) -> str:
    return "|".join(
        "" if value is None else str(value)
        for value in (
            key.bot_id, key.chat_id, key.user_id, key.thread_id,
            key.business_connection_id, key.destiny,
        )
    )


class DbFSMStorage(BaseStorage):
    """FSM-состояние в общей БД: многошаговые формы не теряются при рестарте.

    Хостинг на GitHub Actions перезапускает процесс каждые ~5 минут. С
    MemoryStorage состояние диалога («введи исключения», «введи текст»)
    исчезало, и следующие сообщения пользователя молча игнорировались.

    Чтения кешируются в памяти: middleware загружает состояние на каждое
    сообщение, а в группах сообщений много. В БД пишем только изменения.
    """

    def __init__(self) -> None:
        self._cache: "OrderedDict[str, tuple]" = OrderedDict()
        self._max = 5000

    def _cached(self, key: str):
        item = self._cache.get(key)
        if item is not None:
            self._cache.move_to_end(key)
        return item

    def _remember(self, key: str, state, data) -> None:
        self._cache[key] = (state, data)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)

    async def set_state(self, key: StorageKey, state=None) -> None:
        fsm_key = _fsm_key(key)
        raw = state.state if isinstance(state, State) else state
        cached = self._cached(fsm_key)
        data = cached[1] if cached is not None else {}
        if raw is None and not data:
            try:
                db.fsm_delete(fsm_key)
            except Exception as e:
                log.warning(f"fsm delete failed: {e}")
        else:
            try:
                db.fsm_set_state(fsm_key, raw)
            except Exception as e:
                log.warning(f"fsm set_state failed: {e}")
        self._remember(fsm_key, raw, data)

    async def get_state(self, key: StorageKey):
        fsm_key = _fsm_key(key)
        cached = self._cached(fsm_key)
        if cached is not None:
            return cached[0]
        try:
            state, data = db.fsm_get(fsm_key)
        except Exception as e:
            log.warning(f"fsm get failed: {e}")
            state, data = None, {}
        self._remember(fsm_key, state, data)
        return state

    async def set_data(self, key: StorageKey, data) -> None:
        fsm_key = _fsm_key(key)
        data = dict(data)
        cached = self._cached(fsm_key)
        state = cached[0] if cached is not None else None
        if state is None and not data:
            try:
                db.fsm_delete(fsm_key)
            except Exception as e:
                log.warning(f"fsm delete failed: {e}")
        else:
            try:
                db.fsm_set_data(fsm_key, data)
            except Exception as e:
                log.warning(f"fsm set_data failed: {e}")
        self._remember(fsm_key, state, data)

    async def get_data(self, key: StorageKey):
        fsm_key = _fsm_key(key)
        cached = self._cached(fsm_key)
        if cached is not None:
            return dict(cached[1])
        try:
            state, data = db.fsm_get(fsm_key)
        except Exception as e:
            log.warning(f"fsm get failed: {e}")
            state, data = None, {}
        self._remember(fsm_key, state, data)
        return dict(data)

    async def close(self) -> None:
        self._cache.clear()


dp = Dispatcher(storage=DbFSMStorage())


@session.middleware()
async def _log_api(make_request, _bot, method):
    """Log the outgoing calls that change what the user sees (no secrets)."""
    try:
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText", "AnswerCallbackQuery"}:
            text = getattr(method, "text", None) or ""
            log.info(
                "api %s chat=%s msg=%s text=%r",
                name,
                getattr(method, "chat_id", None),
                getattr(method, "message_id", None),
                str(text)[:70],
            )
    except Exception:
        pass
    return await make_request(_bot, method)


class EventForm(StatesGroup):
    choosing_type = State()
    choosing_time = State()
    entering_custom_time = State()
    choosing_group = State()
    entering_text = State()
    entering_chance = State()
    entering_gift_text = State()
    entering_exceptions = State()
    choosing_publish = State()
    entering_delay = State()


class AdminForm(StatesGroup):
    waiting_username_add = State()
    waiting_username_remove = State()
    waiting_days = State()
    waiting_change_target = State()
    waiting_change_days = State()
    waiting_admin_target = State()
    waiting_broadcast = State()
    waiting_refresh_test = State()


class SubForm(StatesGroup):
    waiting_target_username = State()


MAIN_STICKER = "1846679573179567284"
BACK_STICKER = "425584634348836108"
BOTINFO_CHANNEL = "@botinfo"

_HOST_STARTED_AT = time.monotonic()
AUTO_ACCEPT_ON = "+автопринятие"
AUTO_ACCEPT_OFF = "-автопринятие"
WASSUP_WORDS = {"wassup", "вассап", "васап", "wasap", "wasup", "вацап"}

EVENT_BAN_TEXT = (
    "Ошибка создания ивента\n"
    "Бот сейчас крупно обновляется и для вашего удобства мы запретили создавать "
    "новые ивенты после того как прошел текущий (если есть)."
    "Следите за новостями в канале: @botinfo"
)


def is_owner(user_id: int) -> bool:
    return user_id == config.OWNER_ID


def is_admin(user_id: int) -> bool:
    """Владелец или добавленный админ бота."""
    return is_owner(user_id) or db.is_admin(user_id)


def mention(user: types.User) -> str:
    if user.username:
        return f"@{user.username}"
    return f'<a href="tg://user?id={user.id}">{html.escape(user.first_name or str(user.id))}</a>'


def emoji(key: str) -> str:
    fallbacks = {
        "crown": "👑", "gem": "💎", "warn": "⚠️",
        "cross": "❌", "star": "⭐", "gear": "⚙️",
        "bell": "🔔", "question": "❓", "gift": "🎁", "admin": "🛡️", "allow": "✅",
    }
    eid = config.EMOJI.get(key)
    fb = fallbacks.get(key, "")
    if not eid:
        return fb
    return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'


def fmt_seconds(sec: int) -> str:
    if sec % 60 == 0:
        return f"{sec // 60} мин"
    return f"{sec} сек"


def msk_time(ts: float = None) -> str:
    """Время в МСК независимо от часового пояса сервера."""
    if ts is None:
        base = db.utcnow()
    else:
        base = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).replace(tzinfo=None)
    return (base + datetime.timedelta(hours=3)).strftime("%H:%M")


def has_active_sub(user_id: int) -> bool:
    sub = db.get_subscription(user_id)
    if not sub:
        return False
    return db.subscription_is_active(sub[2])


def ever_had_sub(user_id: int) -> bool:
    sub = db.get_subscription(user_id)
    return sub is not None


async def send_sticker_asset(chat_id: int, path: str, fallback_emoji_id: str = "",
                             fallback_text: str = "❄️") -> bool:
    """Отправляет локальный .tgs как стикер; если файла нет — шлёт эмодзи."""
    try:
        await bot.send_sticker(chat_id, sticker=FSInputFile(path))
        return True
    except Exception as e:
        log.warning(f"sticker asset {path}: {e}")
    if fallback_emoji_id:
        try:
            await bot.send_message(
                chat_id,
                f'<tg-emoji emoji-id="{fallback_emoji_id}">{fallback_text}</tg-emoji>',
                parse_mode="HTML",
            )
            return True
        except Exception as e:
            log.warning(f"sticker fallback {fallback_emoji_id}: {e}")
    return False


async def answer_sticker_asset(message: types.Message, path: str) -> bool:
    try:
        await message.answer_sticker(FSInputFile(path))
        return True
    except Exception as e:
        log.warning(f"answer sticker asset {path}: {e}")
        return False


def back_keyboard(callback_data: str = "back_to_main", text: str = "Назад") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=text, callback_data=callback_data, icon_custom_emoji_id=BACK_STICKER)
    return kb.as_markup()


def main_menu_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Главное меню", callback_data="back_to_main", icon_custom_emoji_id=MAIN_STICKER)
    return kb.as_markup()


def confirm_keyboard(yes_data: str, no_data: str, yes_text: str = "Да, подтвердить") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=yes_text, callback_data=yes_data, icon_custom_emoji_id=config.EMOJI["cross"])
    kb.button(text="Нет, отмена", callback_data=no_data, icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


def rollback_keyboard(user_id: int, expires_at: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(
        text="Откатить",
        callback_data=f"rollback_sub:{user_id}:{expires_at}",
        icon_custom_emoji_id=config.EMOJI["cross"],
    )
    return kb.as_markup()


def publish_choice_keyboard(prefix: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Опубликовать сейчас", callback_data=f"{prefix}:now", icon_custom_emoji_id=config.EMOJI["bell"])
    kb.button(text="Опубликовать позже", callback_data=f"{prefix}:later")
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


def exceptions_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Без исключений", callback_data="exceptions_skip", icon_custom_emoji_id=config.EMOJI["allow"])
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


def publish_delay_keyboard(prefix: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for label, minutes in (("1 мин", 1), ("5 мин", 5), ("10 мин", 10), ("30 мин", 30), ("60 мин", 60)):
        kb.button(text=label, callback_data=f"{prefix}:{minutes}")
    kb.button(text="Своё (минуты)", callback_data=f"{prefix}:custom")
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(3)
    return kb.as_markup()


def event_type_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Перебитие", callback_data="event_type:bump", icon_custom_emoji_id=config.EMOJI["crown"])
    kb.button(text="Подарок за актив в чате", callback_data="event_type:gift", icon_custom_emoji_id=config.EMOJI["gift"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


def frozen_emoji() -> str:
    """Стикер заморозки в тексте сообщения."""
    return f'<tg-emoji emoji-id="{config.FROZEN_EMOJI_ID}">❄️</tg-emoji>'


async def safe_answer(cb: types.CallbackQuery, *args, **kwargs):
    """Ответ на callback, который не роняет обработчик, если query устарел.

    После зависания/перезапуска Telegram отвечает «query is too old», и
    обычный cb.answer() бросает исключение — тогда меню не открывается.
    Здесь ошибку глотаем: главное — показать пользователю новый экран.
    """
    try:
        await cb.answer(*args, **kwargs)
    except Exception as e:
        log.debug("callback answer skipped: %s", e)


async def show_step(cb: types.CallbackQuery, text: str, markup: InlineKeyboardMarkup,
                    parse_mode: str = "HTML"):
    """Редактирует меню на месте. Если нельзя — удаляет старое и шлёт новое."""
    try:
        await cb.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode)
        return
    except Exception as e:
        if "message is not modified" in str(e).lower():
            return
        log.warning(f"show_step edit: {e}")

    # Fallback: сообщение нельзя отредактировать (например, это медиа).
    # Удаляем его, чтобы не оставлять два меню, и отправляем новое.
    try:
        await cb.message.delete()
    except Exception as e:
        log.debug(f"show_step delete: {e}")
    try:
        await cb.message.answer(text, reply_markup=markup, parse_mode=parse_mode)
    except Exception as e:
        log.warning(f"show_step answer: {e}")


async def resolve_target(raw: str, kind: str):
    """Возвращает (user_id, username) из базы бота — без проверки через Telegram."""
    return db.find_user_by_identity(raw)


async def find_subscription_target(raw: str):
    """Ищет пользователя по ID/юзернейму только в базе бота."""
    try:
        uid, name = db.find_user_by_identity(raw)
    except ValueError:
        return None
    sub = db.get_subscription(uid)
    return uid, name, sub[2] if sub else None


def get_event_by_ref(ref: int):
    """Старые панели несут chat_id, новые — номер ивента. Поддерживаем оба."""
    event = db.get_event_by_id(ref)
    if event:
        return event
    return db.get_event(ref)


def events_banned() -> bool:
    return db.get_setting("events_banned") == "1"


def creation_block_reason(user_id: int, chat_id: int, event_type: str,
                          ignore_event_id: int = None, allow_ban: bool = False) -> str:
    """Возвращает причину, по которой ивент создавать нельзя, или пустую строку."""
    # Владелец игнорирует только глобальный бан. Правило «один ивент типа на чат»
    # действует для всех, включая владельца.
    if events_banned() and not allow_ban and not is_owner(user_id):
        return EVENT_BAN_TEXT
    existing = db.find_event_by_type(chat_id, event_type)
    if existing and existing["id"] != ignore_event_id:
        return (
            f"В чате уже есть активный ивент «{event_type_name(event_type)}» "
            f"(Ивент #{existing['id']}).\n"
            "Дождитесь его завершения или отмените через панель управления."
        )
    return ""


def event_type_name(event_type: str) -> str:
    return "Подарок за актив в чате" if event_type == "gift" else "Перебитие"


def should_notify_threshold(threshold: int, hold_seconds: int) -> bool:
    """Порог показываем, если он меньше длительности; 1 минуту — и для ровно 60 секунд."""
    return threshold < hold_seconds or (threshold == 60 and hold_seconds >= 60)


def exceptions_prompt() -> str:
    return (
        f'{emoji("question")} <b>Исключения для ивента</b>\n\n'
        "Добавь по юзернейму через запятую, например: @example,@example,@example\n"
        "Или число ID пользователя. Эти люди <b>не смогут</b> участвовать в ивенте.\n\n"
        "Оставь пустым или нажми «Без исключений», чтобы участвовали все."
    )


def publish_choice_view(data: dict):
    """Текст и клавиатура шага «когда опубликовать» для любого типа ивента."""
    if data.get("event_type") == "gift":
        return (
            f'{emoji("gift")} <b>Подарок за актив в чате</b>\n'
            f"Шанс приза: <b>{data.get('chance') or 0:g}%</b>\n\n"
            "Когда опубликовать ивент?",
            publish_choice_keyboard("gift_publish"),
        )
    return (
        f'{emoji("crown")} <b>Перебитие</b>\n'
        f"Длительность: <b>{fmt_seconds(data['hold_seconds'])}</b>\n\n"
        "Когда опубликовать ивент?",
        publish_choice_keyboard("bump_publish"),
    )


def parse_allowed_users(raw: str):
    """Разбирает список исключений: @nick1,@nick2 или 12345 678.
    Возвращает список ключей: цифровой id (\"12345\") или юзернейм без @ (\"nick\").
    Люди из этого списка НЕ участвуют в ивенте."""
    out = []
    for token in re.split(r"[,\s]+", (raw or "").strip()):
        nick = token.lstrip("@").lower()
        if not nick:
            continue
        uid = None
        if re.fullmatch(r"\d{1,15}", token):
            uid = int(token)
        else:
            try:
                uid, _resolved = db.find_user_by_identity(f"@{nick}")
            except Exception:
                uid = None
        key = str(uid) if uid is not None else nick
        if key not in out:
            out.append(key)
    return out


def is_event_excluded(event: dict, user) -> bool:
    """True, если пользователь в исключениях ивента и не должен в нём участвовать."""
    allowed = event.get("allowed_users") or []
    allowed_ids = {str(x) for x in allowed if str(x).isdigit()}
    allowed_nicks = {f"@{str(x).lstrip('@').lower()}" for x in allowed if not str(x).isdigit()}
    nick = f"@{user.username.lower()}" if user.username else None
    return str(user.id) in allowed_ids or bool(nick and nick in allowed_nicks)


async def show_creation_error(source, text: str, answered: bool = False):
    """Показывает точный текст ошибки и оставляет понятный путь назад."""
    if isinstance(source, types.CallbackQuery):
        if not answered:
            await source.answer()
        markup = main_menu_keyboard()
        try:
            await source.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            await source.message.answer(text, reply_markup=markup, parse_mode="HTML")
        return
    await source.answer(text, reply_markup=main_menu_keyboard(), parse_mode="HTML")


async def ensure_creation_access(message: types.Message, state: FSMContext) -> bool:
    """Проверяет подписку и всегда отвечает, а не молчит при отказе."""
    try:
        allowed = is_admin(message.from_user.id) or has_active_sub(message.from_user.id)
    except Exception as e:
        log.exception(f"access check failed: {e}")
        await message.answer("Не удалось проверить подписку. Попробуй ещё раз.")
        return False
    if allowed:
        return True
    await state.clear()
    await message.answer(
        "Нет активной подписки. Открой /start → «Подписка», чтобы создать ивент.",
        reply_markup=main_menu_keyboard(),
    )
    return False


def can_manage_event(user_id: int, event: dict) -> bool:
    return is_admin(user_id) or (event and event.get("creator_id") == user_id)


def event_controls_markup(event_ref: int, back_data: str = "back_to_my_events") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Статус", callback_data=f"event_status:{event_ref}", icon_custom_emoji_id=config.EMOJI["allow"])
    kb.button(text="Перезапустить", callback_data=f"event_restart:{event_ref}", icon_custom_emoji_id="298925179321283141")
    kb.button(text="Отмена", callback_data=f"event_cancel:{event_ref}", icon_custom_emoji_id="2118692959094759703")
    kb.button(text="Назад", callback_data=back_data, icon_custom_emoji_id=BACK_STICKER)
    kb.button(text="Главное меню", callback_data="back_to_main", icon_custom_emoji_id=MAIN_STICKER)
    kb.adjust(2)
    return kb.as_markup()


async def send_event_controls(user_id: int, chat_id: int, event_type: str,
                               hold_seconds: int = 0, chance: float = 0,
                               chat_title: str = None, event_id: int = None,
                               back_data: str = "back_to_my_events"):
    """Все кнопки управления ивентом уходят в личку создателю."""
    ev = db.get_event_by_id(event_id) if event_id else db.get_event(chat_id)
    event_ref = event_id or (ev or {}).get("id") or chat_id
    live = bool(ev and (ev["active"] or ev.get("publish_at")))

    if chat_title:
        place = f"Группа: <b>{chat_title}</b>"
    else:
        place = f"Группа ID: <code>{chat_id}</code>"
    if event_type == "gift":
        info = f"Шанс приза: <b>{chance:g}%</b>"
        name = "Подарок за актив в чате"
    else:
        info = f"Длительность: <b>{fmt_seconds(hold_seconds)}</b>"
        name = "Перебитие"

    await bot.send_message(
        user_id,
        f'{emoji("gear")} <b>Управление ивентом</b>\n'
        f"Номер: <b>Ивент #{event_ref}</b>\n"
        f"{place}\nТип: <b>{name}</b>\n{info}\n\n"
        "Управление только здесь, в личке бота.",
        reply_markup=event_controls_markup(event_ref, back_data),
        parse_mode="HTML",
    )


async def owner_chat_allowed(user_id: int, chat_id: int) -> bool:
    """Овнер работает только в каналах, где он сам admin/creator."""
    if not is_owner(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, config.OWNER_ID)
        allowed = member.status in ("administrator", "creator")
        if not allowed:
            log.info(f"Овнер не админ в чате {chat_id}. Статус: {member.status}")
        return allowed
    except Exception as e:
        log.warning(f"Не удалось проверить права овнера в {chat_id}: {e}")
        return False


async def get_admin_groups(user_id: int):
    groups = db.get_known_groups()

    if is_owner(user_id):
        valid_groups = []
        for chat_id, title in groups:
            if await owner_chat_allowed(user_id, chat_id):
                valid_groups.append((chat_id, title))
        return valid_groups

    if is_admin(user_id):
        return groups

    valid_groups = []
    for chat_id, title in groups:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            if member.status in ("administrator", "creator"):
                valid_groups.append((chat_id, title))
            else:
                log.info(f"Юзер {user_id} не админ в {title}. Статус: {member.status}")
        except Exception as e:
            log.warning(f"Не удалось проверить права {user_id} в {chat_id}: {e}")
    return valid_groups


def time_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for label, sec in config.TIME_BUTTONS:
        kb.button(text=label, callback_data=f"time:{sec}")
    kb.button(text="✏️ Своё", callback_data="time:custom")
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id="425584634348836108")
    kb.adjust(2)
    return kb.as_markup()


async def groups_keyboard(user_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    groups = await get_admin_groups(user_id)
    
    if not groups:
        kb.button(text="❌ Нет доступных групп (вы не админ)", callback_data="noop")
    else:
        for chat_id, title in groups:
            safe_title = title[:30] + "..." if len(title) > 30 else title
            kb.button(text=safe_title, callback_data=f"grp:{chat_id}")
            
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    return kb.as_markup()


# --- ЛОГИ И АДМИНКА ---
def admin_panel_keyboard(owner: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Выдать подписку", callback_data="admin_add")
    kb.button(text="Обновить тестовую подписку", callback_data="admin_refresh_test")
    kb.button(text="Забрать подписку", callback_data="admin_remove")
    kb.button(text="Забрать подписку у всех", callback_data="admin_remove_all")
    if db.subscriptions_frozen():
        kb.button(text="Разморозить все подписки", callback_data="admin_unfreeze_all", icon_custom_emoji_id=config.EMOJI["allow"])
    else:
        kb.button(text="Заморозить все подписки", callback_data="admin_freeze_all", icon_custom_emoji_id=config.FROZEN_EMOJI_ID)
    kb.button(text="Изменить время подписки", callback_data="admin_changesub")
    kb.button(text="Обновить бесплатную всем", callback_data="admin_free_all")
    kb.button(text="Уведомление всем", callback_data="admin_broadcast")
    kb.button(text="Запретить ивенты", callback_data="admin_ban_events", icon_custom_emoji_id=config.EMOJI["cross"])
    kb.button(text="Разрешить ивенты", callback_data="admin_unban_events", icon_custom_emoji_id=config.EMOJI["allow"])
    kb.button(text="Статистика", callback_data="admin_stats", icon_custom_emoji_id=config.EMOJI["gem"])
    kb.button(text="Все ивенты", callback_data="admin_all_events", icon_custom_emoji_id=config.EMOJI["gear"])
    kb.button(text="Отменить все ивенты", callback_data="admin_cancel_all_events", icon_custom_emoji_id=config.EMOJI["cross"])
    if owner:
        kb.button(text="Добавить админа", callback_data="admin_add_admin", icon_custom_emoji_id=config.EMOJI["admin"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


@dp.my_chat_member()
async def on_bot_added(event: types.ChatMemberUpdated):
    if event.chat.type in ("group", "supergroup"):
        if event.new_chat_member.status == "administrator":
            db.add_known_group(event.chat.id, event.chat.title)


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text == "/setlogs")
async def set_logs_cmd(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    db.set_setting("log_chat_id", str(message.chat.id))
    await message.answer("✅ Эта группа назначена для логов!")


async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    """Только реальный администратор этого чата, а не глобальный админ бота."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator", "owner")
    except Exception as e:
        log.warning(f"chat admin check {chat_id}/{user_id}: {e}")
        return False


@dp.message(F.chat.type.in_({"group", "supergroup"}), Command("stopevent"))
async def stopevent_cmd(message: types.Message):
    """Останавливает активные ивенты в чате и пишет, кто это сделал."""
    events = db.get_active_events_for_chat(message.chat.id)
    if not events:
        await message.answer("Активных ивентов в этом чате нет.")
        return

    allowed = [ev for ev in events if can_manage_event(message.from_user.id, ev)]
    if not allowed:
        await message.answer("❌ Останавливать ивент может только владелец, админ или создатель ивента.")
        return

    for ev in allowed:
        db.deactivate_event(message.chat.id, event_id=ev["id"])

    kinds = ", ".join(event_type_name(ev["event_type"]) for ev in allowed)
    await message.answer(
        f"🛑 <b>Ивент остановлен</b>\n"
        f"Тип: {kinds}\n"
        f"Остановил: {mention(message.from_user)}",
        parse_mode="HTML",
    )


@dp.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text.lower().in_({AUTO_ACCEPT_ON, AUTO_ACCEPT_OFF}),
)
async def auto_accept_toggle(message: types.Message):
    if not await is_chat_admin(message.chat.id, message.from_user.id):
        await message.answer("❌ Включать и выключать автопринятие может только админ чата.")
        return

    enabled = message.text.strip().lower() == AUTO_ACCEPT_ON
    db.set_setting(f"auto_accept:{message.chat.id}", "1" if enabled else "0")
    if enabled:
        await message.answer("✅ Автопринятие включено: новые заявки на вступление будут приниматься автоматически.")
    else:
        await message.answer("⛔ Автопринятие выключено: заявки снова нужно принимать вручную.")


@dp.chat_join_request()
async def auto_accept_join_request(request: types.ChatJoinRequest):
    if db.get_setting(f"auto_accept:{request.chat.id}") != "1":
        return
    try:
        await bot.approve_chat_join_request(request.chat.id, request.from_user.id)
        log.info("Автопринятие заявки %s в %s", request.from_user.id, request.chat.id)
    except Exception as e:
        log.warning(f"auto approve join {request.chat.id}/{request.from_user.id}: {e}")


@dp.callback_query(F.data.startswith("rollback_sub:"))
async def rollback_sub_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        return
    expires_at = parts[2]
    sub_row = db.get_subscription(user_id)
    if not sub_row or sub_row[2] != expires_at:
        await safe_answer(cb, "Подписка уже изменена или откачена.", show_alert=True)
        return
    await cb.message.edit_text(
        (cb.message.html_text or "") + "\n\n↩️ <b>Подтвердите откат выдачи подписки.</b>",
        parse_mode="HTML",
        reply_markup=confirm_keyboard(f"rollback_confirm:{user_id}:{expires_at}", "rollback_no", "Да, откатить"),
    )


@dp.callback_query(F.data.startswith("rollback_confirm:"))
async def rollback_confirm_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        return
    expires_at = parts[2]
    sub_row = db.get_subscription(user_id)
    if not sub_row or sub_row[2] != expires_at:
        await safe_answer(cb, "Подписка уже изменена или откачена.", show_alert=True)
        return
    db.remove_subscription(user_id)
    try:
        text = (cb.message.html_text or "").replace("\n\n↩️ <b>Подтвердите откат выдачи подписки.</b>", "")
        await cb.message.edit_text(
            text + "\n\n↩️ <b>Подписка откачена.</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
    except Exception as e:
        log.warning(f"rollback log edit: {e}")


@dp.callback_query(F.data == "rollback_no")
async def rollback_no_cb(cb: types.CallbackQuery):
    await safe_answer(cb, "Откат отменён.")
    try:
        await cb.message.edit_text(
            (cb.message.html_text or "").replace("\n\n↩️ <b>Подтвердите откат выдачи подписки.</b>", ""),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
    except Exception:
        pass


@dp.message(F.chat.type == "private", F.text == "/admin")
async def admin_cmd(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    markup = admin_panel_keyboard(is_owner(message.from_user.id))
    await message.answer("<b>Админ-панель</b>", reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data == "admin_panel")
async def admin_panel_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()

    markup = admin_panel_keyboard(is_owner(cb.from_user.id))
    await show_step(cb, "<b>Админ-панель</b>", markup)


@dp.callback_query(F.data == "admin_add")
async def admin_add_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="По юзернейму", callback_data="admin_by:username:add")
    kb.button(text="По ID", callback_data="admin_by:id:add")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await show_step(cb, "<b>Выдать подписку</b>\n\nВыбери, как указать пользователя:", kb.as_markup())


@dp.callback_query(F.data == "admin_remove")
async def admin_remove_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="По юзернейму", callback_data="admin_by:username:remove")
    kb.button(text="По ID", callback_data="admin_by:id:remove")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await show_step(cb, "<b>Забрать подписку</b>\n\nВыбери, как указать пользователя:", kb.as_markup())


@dp.callback_query(F.data.startswith("admin_by:"))
async def admin_by_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    _, kind, action = cb.data.split(":")
    await state.update_data(target_kind=kind)
    await state.set_state(AdminForm.waiting_username_add if action == "add" else AdminForm.waiting_username_remove)
    if kind == "id":
        prompt = "Введи <b>ID пользователя</b> (только цифры). Поиск идёт по базе бота."
    else:
        prompt = "Введи <b>юзернейм</b> (например, @username). Поиск идёт по базе бота — без проверки через Telegram."
    await show_step(cb, prompt, back_keyboard("admin_panel"))


@dp.callback_query(F.data == "admin_refresh_test")
async def admin_refresh_test_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    await state.set_state(AdminForm.waiting_refresh_test)
    await show_step(
        cb,
        "🧪 <b>Обновить тестовую подписку</b>\n\n"
        "Введи юзернейм (например, @username) или ID пользователя.\n"
        "Тестовая подписка будет выдана заново на 1 день.",
        back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_refresh_test, F.text)
async def admin_refresh_test_target(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    found = await find_subscription_target(message.text)
    if not found:
        await message.answer(
            "❌ Пользователь не найден в базе бота.\n"
            "Попроси его сначала написать боту /start, затем повтори.",
            reply_markup=back_keyboard("admin_panel"),
        )
        return
    uid, uname, _old_exp = found
    await state.clear()
    new_exp = db.expiry_after_days(1)
    db.set_subscription(uid, uname, new_exp, "Тестовая")
    safe = html.escape(str(uname or uid))
    try:
        await bot.send_message(
            uid,
            f"🧪 <b>Тестовая подписка обновлена</b>\n"
            f"Она снова действует 1 день — до <b>{db.display_expiry(new_exp)}</b>.",
            parse_mode="HTML",
        )
    except Exception as e:
        log.warning(f"refresh test notify {uid}: {e}")
    await message.answer(
        f"✅ Тестовая подписка для <b>{safe}</b> (ID: <code>{uid}</code>) "
        f"обновлена до <b>{db.display_expiry(new_exp)}</b>.",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_username_add, F.text)
async def process_add_username(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    data = await state.get_data()
    try:
        user_id, username = await resolve_target(message.text, data.get("target_kind", "username"))
    except ValueError as e:
        await message.answer(f"❌ {e}\n\nПопробуй ещё раз:", reply_markup=back_keyboard("admin_panel"))
        return

    await state.update_data(target_user_id=user_id, target_username=username)
    await state.set_state(AdminForm.waiting_days)
    kb = InlineKeyboardBuilder()
    days = [("1 день (тест)", 1), ("7 дней", 7), ("14 дней", 14), ("30 дней", 30), ("60 дней", 60), ("90 дней", 90), ("180 дней", 180), ("Навсегда", 36500)]
    for label, d in days:
        kb.button(text=label, callback_data=f"subdays:{d}")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id="425584634348836108")
    kb.adjust(2)
    await message.answer(
        f"Пользователь найден: <b>{username}</b> (ID: <code>{user_id}</code>).\nВыбери срок подписки:",
        reply_markup=kb.as_markup(), parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("subdays:"))
async def process_sub_days(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    days = int(cb.data.split(":")[1])
    data = await state.get_data()
    await state.clear()
    user_id = data.get("target_user_id")
    username = data.get("target_username")
    if not user_id or not username:
        await safe_answer(cb, "Сначала укажи пользователя заново.", show_alert=True)
        return
    await safe_answer(cb)

    new_exp = db.expiry_after_days(days)
    db.set_subscription(user_id, username, new_exp, "Premium")
    forever = db.is_forever(new_exp)
    until_text = "навсегда" if forever else f"до {db.display_expiry(new_exp)}"
    period_text = "навсегда" if forever else f"на {days} дней"

    log_id = db.get_setting("log_chat_id")
    if log_id:
        try:
            await bot.send_message(
                int(log_id),
                f"👑 Админ выдал подписку <b>{html.escape(username)}</b> (ID: {user_id}) "
                f"{period_text}.\nДо: {db.display_expiry(new_exp)}",
                parse_mode="HTML",
                reply_markup=rollback_keyboard(user_id, new_exp),
            )
        except Exception:
            pass

    await cb.message.edit_text(
        f"✅ Подписка для <b>{username}</b> (ID: <code>{user_id}</code>) выдана {until_text}!",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_username_remove, F.text)
async def process_remove_username(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    data = await state.get_data()
    raw = message.text.strip()
    try:
        user_id, username = await resolve_target(raw, data.get("target_kind", "username"))
    except ValueError as e:
        await message.answer(f"❌ {e}", reply_markup=back_keyboard("admin_panel"))
        return

    await state.update_data(remove_user_id=user_id, remove_username=username)
    label = html.escape(f"@{username}") if username else "пользователь"
    await message.answer(
        f"⚠️ Забрать подписку у <b>{label}</b> (ID: <code>{user_id}</code>)?",
        parse_mode="HTML",
        reply_markup=confirm_keyboard("admin_remove_confirm", "admin_remove_no", "Да, забрать"),
    )


@dp.callback_query(F.data == "admin_remove_confirm")
async def admin_remove_confirm_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    data = await state.get_data()
    await state.clear()
    uid = data.get("remove_user_id")
    if uid:
        removed = db.remove_subscription(uid)
    else:
        removed = db.remove_subscription_by_username(data.get("remove_username") or "")
    await cb.message.edit_text(
        f"✅ Подписка забрана (записей: <b>{removed}</b>).",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.callback_query(F.data == "admin_remove_no")
async def admin_remove_no_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb, "Отмена.")
    await state.clear()
    await cb.message.edit_text("Отмена — подписка не тронута.", reply_markup=back_keyboard("admin_panel"))


@dp.callback_query(F.data == "admin_list")
async def admin_list_cb(cb: types.CallbackQuery):
    # Старая кнопка из прошлых сообщений: список пользователей теперь в статистике.
    await stats_users_cb(cb)


def display_label(username, user_id=None) -> str:
    name = str(username or user_id or "без имени")
    return f"@{name}" if re.fullmatch(r"[A-Za-z0-9_]{2,32}", name) else name


def trim_text(text: str, limit: int = 3900) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut + "\n… (список обрезан: лимит сообщения Telegram)"


@dp.callback_query(F.data == "admin_stats")
async def admin_stats_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await show_step(cb, stats_main_text(), stats_menu_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data == "back_to_stats")
async def back_to_stats_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await show_step(cb, stats_main_text(), stats_menu_keyboard(), parse_mode="HTML")


def sub_kind(status: str) -> str:
    value = (status or "").strip().lower()
    if "тест" in value or value in {"test", "trial"}:
        return "test"
    return "premium"


def sub_until(expires_at: str) -> str:
    return "Бесконечно" if db.is_forever(expires_at) else db.display_expiry(expires_at)


def sub_line(uid, uname, exp, status) -> str:
    return (
        f"• {display_label(uname, uid)} (ID <code>{uid}</code>) — "
        f"{sub_until(exp)} · {html.escape(str(status or '—'))}"
    )


def stats_main_text() -> str:
    subs = db.get_all_subscriptions()
    premium = sum(1 for s in subs if sub_kind(s[3]) == "premium")
    tests = sum(1 for s in subs if sub_kind(s[3]) == "test")
    forever = sum(1 for s in subs if db.is_forever(s[2]))
    frozen = db.subscriptions_frozen()
    frozen_at = db.frozen_started_at() if frozen else 0.0
    active = 0
    for _uid, _uname, exp, _status in subs:
        if db.subscription_is_active(exp, frozen=frozen, frozen_at=frozen_at):
            active += 1
    stats = db.get_payment_stats()
    lines = [
        "📊 <b>Статистика StaticGram</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"👥 Пользователей в базе: <b>{len(db.get_all_bot_users())}</b>",
        f"🛡️ Админов: <b>{len(db.get_admins())}</b>",
        f"💬 Групп с ботом: <b>{len(db.get_known_groups())}</b>",
        f"⚙️ Активных/запланированных ивентов: <b>{len(db.get_user_events(0, include_all=True))}</b>",
        "",
        "💎 <b>Подписки</b>",
        f"• Всего: <b>{len(subs)}</b>",
        f"• Премиум: <b>{premium}</b>",
        f"• Тестовые: <b>{tests}</b>",
        f"• Бессрочные: <b>{forever}</b>",
        f"• Сейчас активны: <b>{active}</b>",
        f"• Заморозка: <b>{'включена ❄️' if frozen else 'выключена'}</b>",
        "",
        "💰 <b>Оплаты</b>",
        f"• Всего звёзд: <b>{stats['stars']}</b>",
        f"• За подписки: <b>{stats['sub_stars']}</b>",
        f"• Покупок: <b>{stats['sub_payments']}</b>",
    ]
    return "\n".join(lines)


def stats_menu_keyboard() -> InlineKeyboardMarkup:
    subs = db.get_all_subscriptions()
    premium = sum(1 for s in subs if sub_kind(s[3]) == "premium")
    tests = sum(1 for s in subs if sub_kind(s[3]) == "test")
    groups = len(db.get_known_groups())
    users = len(db.get_all_bot_users())
    kb = InlineKeyboardBuilder()
    kb.button(text=f"💎 Премиум подписки ({premium})", callback_data="stats_subs:premium")
    kb.button(text=f"🧪 Тестовые подписки ({tests})", callback_data="stats_subs:test")
    kb.button(text=f"🎁 Выданные подписки ({len(subs)})", callback_data="stats_subs:issued")
    kb.button(text=f"👥 Пользователи ({users})", callback_data="stats_users")
    kb.button(text=f"💬 Группы с ботом ({groups})", callback_data="stats_groups")
    kb.button(text="💰 Оплаты подробно", callback_data="stats_payments")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    return kb.as_markup()


@dp.callback_query(F.data.startswith("stats_subs:"))
async def stats_subs_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    kind = cb.data.split(":", 1)[1]
    await safe_answer(cb)

    subs = db.get_all_subscriptions()
    if kind == "premium":
        title = "💎 <b>Премиум подписки</b>"
        rows = [s for s in subs if sub_kind(s[3]) == "premium"]
    elif kind == "test":
        title = "🧪 <b>Тестовые подписки</b>"
        rows = [s for s in subs if sub_kind(s[3]) == "test"]
    else:
        title = "🎁 <b>Выданные подписки</b>"
        rows = list(subs)

    rows.sort(key=lambda r: (r[1] or str(r[0])).lower())
    lines = [title, f"Всего: <b>{len(rows)}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("Список пуст.")
    else:
        lines.extend(sub_line(*row) for row in rows)
    await show_step(cb, trim_text("\n".join(lines)), back_keyboard("back_to_stats"), parse_mode="HTML")


@dp.callback_query(F.data == "stats_users")
async def stats_users_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    users = db.get_all_bot_users()
    lines = ["👥 <b>Пользователи бота</b>", f"Всего: <b>{len(users)}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not users:
        lines.append("Список пуст.")
    else:
        for uid, uname in users:
            lines.append(f"• {display_label(uname, uid)} (ID <code>{uid}</code>)")
    await show_step(cb, trim_text("\n".join(lines)), back_keyboard("back_to_stats"), parse_mode="HTML")


@dp.callback_query(F.data == "stats_groups")
async def stats_groups_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    groups = db.get_known_groups()
    lines = ["💬 <b>Группы с ботом</b>", f"Всего: <b>{len(groups)}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not groups:
        lines.append("Список пуст.")
    else:
        for chat_id, title in sorted(groups, key=lambda g: (g[1] or "").lower()):
            lines.append(f"• {html.escape(str(title or 'без названия'))} — <code>{chat_id}</code>")
    await show_step(cb, trim_text("\n".join(lines)), back_keyboard("back_to_stats"), parse_mode="HTML")


@dp.callback_query(F.data == "stats_payments")
async def stats_payments_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    stats = db.get_payment_stats()
    lines = [
        "💰 <b>Оплаты</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"⭐ Всего звёзд: <b>{stats['stars']}</b>",
        f"⭐ За подписки: <b>{stats['sub_stars']}</b>",
        f"🛒 Покупок подписки: <b>{stats['sub_payments']}</b>",
        f"✅ Успешных оплат всего: <b>{stats['payments']}</b>",
        "",
        "👤 <b>Кто платил</b>",
    ]
    payers = db.get_payer_stats()
    if payers:
        for payer_id, uname, count, stars, days in payers:
            lines.append(
                f"• {display_label(uname, payer_id)} (ID <code>{payer_id}</code>) — "
                f"{int(stars)}⭐, оплат {int(count)}, куплено {int(days)} дн."
            )
    else:
        lines.append("• Оплат пока нет.")

    lines.extend(["", "🎁 <b>Кому куплены подписки</b>"])
    recipients = db.get_recipient_purchase_days()
    if recipients:
        for rid, uname, days, count in recipients:
            lines.append(
                f"• {display_label(uname, rid)} (ID <code>{rid}</code>) — "
                f"{int(days)} дн., покупок {int(count)}"
            )
    else:
        lines.append("• Покупок пока нет.")
    await show_step(cb, trim_text("\n".join(lines)), back_keyboard("back_to_stats"), parse_mode="HTML")


@dp.callback_query(F.data == "admin_all_events")
async def admin_all_events_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)

    events = db.get_user_events(0, include_all=True)
    kb = InlineKeyboardBuilder()
    if not events:
        text = "🗂 Все ивенты\n\nТекущих и запланированных ивентов нет."
    else:
        text = "🗂 Все текущие и запланированные ивенты\n\nНажми на номер, чтобы открыть управление:"
        titles = dict(db.get_known_groups())
        for ev in events:
            status = "⏳" if ev.get("publish_at") and not ev["active"] else "✅"
            kind = "подарок" if ev["event_type"] == "gift" else "перебитие"
            place = titles.get(ev["chat_id"], str(ev["chat_id"]))
            label = f"{status} Ивент #{ev['id']} · {kind} · {place}"
            kb.button(text=label[:64], callback_data=f"admin_event:{ev['id']}")
        kb.adjust(1)
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id=BACK_STICKER)
    await show_step(cb, text, kb.as_markup(), parse_mode=None)


@dp.callback_query(F.data == "back_to_admin_events")
async def back_to_admin_events_cb(cb: types.CallbackQuery):
    # CallbackQuery — frozen pydantic-модель: data нельзя менять in-place.
    await admin_all_events_cb(cb.model_copy(update={"data": "admin_all_events"}))


@dp.callback_query(F.data == "admin_cancel_all_events")
async def admin_cancel_all_events_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    active = len(db.get_all_active_events())
    scheduled = len(db.get_scheduled_events())
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, отменить все ивенты", callback_data="admin_cancel_all_events_confirm")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    await show_step(
        cb,
        "⚠️ <b>Отменить все ивенты?</b>\n\n"
        f"Активных: <b>{active}</b>\n"
        f"Запланированных: <b>{scheduled}</b>\n\n"
        "Победители и прогресс будут сброшены.",
        kb.as_markup(),
    )


@dp.callback_query(F.data == "admin_cancel_all_events_confirm")
async def admin_cancel_all_events_confirm_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    count = db.deactivate_all_events()
    await show_step(
        cb,
        f"🛑 <b>Все ивенты отменены.</b>\n\nОтменено: <b>{count}</b>",
        back_keyboard("admin_panel"),
    )


@dp.callback_query(F.data == "admin_remove_all")
async def admin_remove_all_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, забрать у всех", callback_data="admin_remove_all_confirm")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await show_step(cb, "⚠️ Забрать подписку <b>у всех пользователей</b>?", kb.as_markup())


@dp.callback_query(F.data == "admin_remove_all_confirm")
async def admin_remove_all_confirm_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    await state.clear()
    count = db.remove_all_subscriptions()
    await show_step(
        cb,
        f"✅ Подписки забраны у <b>{count}</b> пользователей.",
        back_keyboard("admin_panel"),
    )


async def notify_subscriptions_frozen():
    """Стикер-снежинка + понятное сообщение каждому, у кого есть подписка."""
    subs = db.get_all_subscriptions()
    text = (
        f"{frozen_emoji()} <b>Все подписки заморожены</b>\n\n"
        "Срок действия не уменьшается, пока заморозка включена. "
        "После разморозки время продолжит идти с того же места."
    )
    for uid, _uname, _exp, _status in subs:
        # Стикер-снежинка TGP (990802966429491733): file_id → ID → локальный .tgs.
        sent = False
        try:
            await bot.send_sticker(uid, sticker=config.FREEZE_STICKER_FILE_ID)
            sent = True
        except Exception as e:
            log.warning(f"freeze sticker file_id {uid}: {e}")
        if not sent:
            try:
                await bot.send_sticker(uid, sticker=config.FREEZE_STICKER)
                sent = True
            except Exception as e:
                log.warning(f"freeze sticker {uid}: {e}")
        if not sent:
            try:
                await bot.send_sticker(uid, sticker=FSInputFile(config.FREEZE_STICKER_PATH))
            except Exception as e:
                log.warning(f"freeze local sticker {uid}: {e}")
        try:
            await bot.send_message(uid, text, parse_mode="HTML")
        except Exception as e:
            log.warning(f"freeze message {uid}: {e}")


@dp.callback_query(F.data == "admin_freeze_all")
async def admin_freeze_all_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    if db.subscriptions_frozen():
        await show_step(
            cb,
            f"{frozen_emoji()} Подписки уже заморожены. Сроки не уменьшаются.",
            back_keyboard("admin_panel"),
        )
        return

    count = db.freeze_all_subscriptions()
    await notify_subscriptions_frozen()
    await show_step(
        cb,
        f"{frozen_emoji()} Подписки заморожены: <b>{count}</b>\n\n"
        "Все сроки остановлены. Всем подписчикам отправлено уведомление.",
        back_keyboard("admin_panel"),
    )


async def notify_subscriptions_unfrozen():
    """Стикер-разморозка + сообщение каждому, у кого есть подписка."""
    subs = db.get_all_subscriptions()
    text = (
        "\u2600\ufe0f <b>Все подписки разморожены</b>\n\n"
        "Срок действия снова идёт. Время заморозки добавлено к каждому сроку — "
        "ничего не потеряно."
    )
    for uid, _uname, _exp, _status in subs:
        # Стикер разморозки TGP (5807654210715522568): file_id → ID.
        try:
            await bot.send_sticker(uid, sticker=config.UNFREEZE_STICKER_FILE_ID)
        except Exception as e:
            log.warning(f"unfreeze sticker file_id {uid}: {e}")
            try:
                await bot.send_sticker(uid, sticker=config.UNFREEZE_STICKER)
            except Exception as e2:
                log.warning(f"unfreeze sticker {uid}: {e2}")
                try:
                    await bot.send_sticker(uid, sticker=FSInputFile(config.UNFREEZE_STICKER_PATH))
                except Exception as e3:
                    log.warning(f"unfreeze local sticker {uid}: {e3}")
        try:
            await bot.send_message(uid, text, parse_mode="HTML")
        except Exception as e:
            log.warning(f"unfreeze message {uid}: {e}")


@dp.callback_query(F.data == "admin_unfreeze_all")
async def admin_unfreeze_all_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    if not db.subscriptions_frozen():
        await show_step(cb, "Подписки и так не заморожены.", back_keyboard("admin_panel"))
        return
    count = db.unfreeze_all_subscriptions()
    await notify_subscriptions_unfrozen()
    await show_step(
        cb,
        f"✅ <b>Подписки разморожены: {count}</b>\n\n"
        "К каждому сроку добавлено время заморозки — ничего не потеряно.",
        back_keyboard("admin_panel"),
    )


# --- ДОБАВЛЕНИЕ АДМИНА ---
@dp.callback_query(F.data == "admin_add_admin")
async def admin_add_admin_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        await safe_answer(cb, "Только владелец может добавлять админов!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    await state.set_state(AdminForm.waiting_admin_target)
    await show_step(cb, "Введи <b>юзернейм</b> или <b>ID</b> нового админа:", back_keyboard("admin_panel"))


@dp.message(AdminForm.waiting_admin_target, F.text)
async def admin_add_admin_target(message: types.Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    raw = message.text.strip()
    found = await find_subscription_target(raw)
    if not found:
        await message.answer(
            "❌ Пользователь не найден в базе бота.\n"
            "Попроси его сначала написать боту /start, затем повтори.",
            reply_markup=back_keyboard("admin_panel"),
        )
        return
    user_id, username, _ = found

    await state.clear()
    db.add_admin(user_id, username)
    safe = html.escape(username)
    await message.answer(
        f"✅ <b>{safe}</b> (ID: <code>{user_id}</code>) теперь админ бота.",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


# --- ИЗМЕНЕНИЕ ОСТАТКА ПОДПИСКИ ---
@dp.message(F.chat.type == "private", F.text.in_({"/changesub", "/subchange"}))
async def changesub_cmd(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    await state.clear()
    await state.set_state(AdminForm.waiting_change_target)
    await message.answer(
        "Введи <b>юзернейм</b> или <b>ID</b> пользователя:",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.callback_query(F.data == "admin_changesub")
async def admin_changesub_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    await state.clear()
    await state.set_state(AdminForm.waiting_change_target)
    await show_step(cb, "Введи <b>юзернейм</b> или <b>ID</b> пользователя:", back_keyboard("admin_panel"))


@dp.message(AdminForm.waiting_change_target, F.text)
async def changesub_target(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    found = await find_subscription_target(message.text)
    if not found:
        await message.answer(
            "❌ Пользователь/подписка не найдены. Проверь юзернейм или ID.",
            reply_markup=back_keyboard("admin_panel"),
        )
        return
    user_id, username, exp = found
    await state.update_data(change_user_id=user_id, change_username=username)
    await state.set_state(AdminForm.waiting_change_days)
    safe = html.escape(username)
    await message.answer(
        f"Пользователь: <b>{safe}</b> (ID: <code>{user_id}</code>)\n"
        f"Действует до: <b>{exp or 'нет подписки'}</b>\n\n"
        f"Введи изменение в днях:\n"
        f"<b>+7</b> — добавить 7 дней, <b>-3</b> — убрать 3 дня.",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_change_days, F.text)
async def changesub_days(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    raw = message.text.strip().replace(" ", "")
    try:
        delta = int(raw)
    except ValueError:
        await message.answer(
            "Нужно целое число дней, например +7 или -3:",
            reply_markup=back_keyboard("admin_panel"),
        )
        return

    data = await state.get_data()
    await state.clear()
    user_id = data.get("change_user_id")
    username = data.get("change_username")
    if not user_id:
        await message.answer("❌ Сначала укажи пользователя.", reply_markup=back_keyboard("admin_panel"))
        return

    new_exp = db.change_subscription_time(user_id, delta, username)
    if new_exp is None:
        text = "✅ Подписка снята (или не найдена)." if delta < 0 else "❌ Не удалось изменить подписку."
    else:
        text = f"✅ Остаток подписки изменён на <b>{delta:+d} дн.</b>\nТеперь действует до <b>{new_exp}</b>."
    await message.answer(text, parse_mode="HTML", reply_markup=back_keyboard("admin_panel"))


@dp.callback_query(F.data == "admin_free_all")
async def admin_free_all_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id): return
    await safe_answer(cb)
    subs = db.get_all_subscriptions()
    new_exp = db.expiry_after_days(1)
    count = 0
    for uid, uname, exp, status in subs:
        if not has_active_sub(uid):
            db.set_subscription(uid, uname, new_exp, "Тестовая")
            count += 1
    await show_step(
        cb,
        f"✅ Выдана бесплатная подписка на 1 день для {count} пользователей.",
        back_keyboard("admin_panel"),
    )


@dp.callback_query(F.data == "admin_ban_events")
async def admin_ban_events_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    db.set_setting("events_banned", "1")
    await safe_answer(cb, "Новые ивенты запрещены (кроме владельца).", show_alert=True)


@dp.callback_query(F.data == "admin_unban_events")
async def admin_unban_events_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    db.set_setting("events_banned", "0")
    await safe_answer(cb, "Создание ивентов снова разрешено.", show_alert=True)


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await state.set_state(AdminForm.waiting_broadcast)
    await show_step(
        cb,
        "📢 <b>Уведомление всем пользователям</b>\n\n"
        "Напиши текст — он уйдёт в личку всем, кто запускал бота.",
        back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_broadcast, F.text)
async def admin_broadcast_send(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    text = message.text
    await state.clear()

    users = db.get_all_bot_users()
    sent = 0
    failed = 0
    for user_id, _ in users:
        try:
            await bot.send_message(user_id, text)
            sent += 1
        except Exception as e:
            failed += 1
            log.warning("broadcast to %s failed: %s", user_id, e)

    await message.answer(
        f"✅ Уведомление отправлено: <b>{sent}</b>\n❌ Не доставлено: <b>{failed}</b>",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


# --- МАГАЗИН ПОДПИСОК ---
TARIFFS = [
    (7, 1500), (14, 2500), (30, 4250), (60, 7500),
    (90, 8750), (180, 12500), (36500, 25000),
]


def tariff_keyboard(target_id: int = 0) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for days, stars in TARIFFS:
        label = f"{days} дней — {stars} ⭐" if days < 36500 else f"Навсегда — {stars} ⭐"
        kb.button(text=label, callback_data=f"pay:{days}:{stars}:{target_id}")
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(2)
    return kb.as_markup()


@dp.callback_query(F.data == "buy_sub")
async def buy_sub_menu(cb: types.CallbackQuery):
    await safe_answer(cb)
    db.register_user(cb.from_user.id, cb.from_user.username or cb.from_user.first_name)

    # tariff_keyboard() возвращает готовую разметку — добавлять кнопки в неё нельзя.
    kb = InlineKeyboardBuilder()
    for days, stars in TARIFFS:
        label = f"{days} дней — {stars} ⭐" if days < 36500 else f"Навсегда — {stars} ⭐"
        kb.button(text=label, callback_data=f"pay:{days}:{stars}:0")
    kb.button(text="Купить для другого (@Username)", callback_data="sub_other:buy",
              icon_custom_emoji_id=config.EMOJI["star"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(2)

    text = (
        "💎 <b>Магазин подписок</b>\n\n"
        "Выбери подходящий тариф. Оплата происходит в звёздах.\n\n"
        f'{emoji("warn")} <b>Покупая подписку, вы соглашаетесь с правилами:</b> @botinfo'
    )
    # Не удаляем исходное сообщение: после delete answer/edit часто не доходит.
    await show_step(cb, text, kb.as_markup())


@dp.callback_query(F.data.startswith("pay:"))
async def process_payment(cb: types.CallbackQuery):
    await safe_answer(cb)
    parts = cb.data.split(":")
    days = int(parts[1])
    stars = int(parts[2])
    target_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    try:
        await bot.send_invoice(
            chat_id=cb.from_user.id,
            title=f"Подписка на {days} дней" if days < 36500 else "Подписка навсегда",
            description=f"Доступ к созданию ивентов в боте на {days} дней.",
            payload=f"sub_{days}_{target_id}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Подписка", amount=stars)],
        )
    except Exception as e:
        await safe_answer(cb, f"Ошибка при создании счёта: {e}", show_alert=True)


@dp.pre_checkout_query()
async def process_pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    amount = message.successful_payment.total_amount
    payer_id = message.from_user.id
    payer_name = message.from_user.username or message.from_user.first_name

    if payload.startswith("sub_"):
        parts = payload.split("_")
        days = int(parts[1])
        target = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        user_id = payer_id
        username = payer_name
        recipient_note = ""

        if target and target != payer_id:
            user_id = target
            known = db.get_subscription(target)
            known_name = dict(db.get_all_bot_users()).get(target)
            username = (known[1] if known else None) or known_name or str(target)
            recipient_note = f"\nПолучатель: <b>{html.escape(username)}</b> (ID: <code>{user_id}</code>)."

        new_exp = db.expiry_after_days(days)
        db.set_subscription(user_id, username, new_exp, "Premium")
        db.register_user(user_id, username)
        db.record_payment(
            payer_id, payer_name, user_id, username,
            days, amount, "sub", payload,
        )
        forever = db.is_forever(new_exp)
        tariff_text = "навсегда" if forever else f"{days} дней"
        activation_text = (
            "Подписка активирована <b>навсегда</b>."
            if forever else
            f"Подписка активирована до <b>{db.display_expiry(new_exp)}</b>."
        )

        await message.answer(
            f"✅ <b>Спасибо за покупку!</b>\n"
            f"{activation_text}{recipient_note}\n"
            f"Теперь вы можете создавать ивенты!",
            parse_mode="HTML"
        )
        
        log_id = db.get_setting("log_chat_id")
        if log_id:
            try:
                await bot.send_message(
                    int(log_id), 
                    f"💰 <b>Новая покупка!</b>\n"
                    f"👤 Получатель: @{html.escape(username)} (ID: {user_id})\n"
                    f"💳 Оплатил: @{html.escape(payer_name)} (ID: {payer_id})\n"
                    f"📅 Тариф: {tariff_text}\n"
                    f"⭐ Сумма: {amount} звёзд",
                    parse_mode="HTML",
                    reply_markup=rollback_keyboard(user_id, new_exp),
                )
            except:
                pass
        
        await start_private(message)
    else:
        db.register_user(payer_id, payer_name)
        db.record_payment(
            payer_id, payer_name, payer_id, payer_name,
            0, amount, "donation", payload,
        )
        await message.answer(
            f"⭐ <b>Спасибо за поддержку!</b>\n"
            f"Вы пожертвовали <b>{amount} звёзд</b>.",
            parse_mode="HTML"
        )


# --- ОСНОВНЫЕ КОМАНДЫ ---
def main_menu(user_id: int, username: str):
    """Одно меню для /start и «Назад». Всё состояние — одним запросом к БД."""
    access = db.get_user_access(user_id)
    admin = is_owner(user_id) or access["is_admin"]
    kb = InlineKeyboardBuilder()

    if not admin and not access["has_sub"]:
        kb.button(text="Купить подписку", callback_data="buy_sub", icon_custom_emoji_id=config.EMOJI["gem"])
        if not access["ever"]:
            kb.button(text="Получить тестовую подписку", callback_data="get_test_sub", icon_custom_emoji_id=config.EMOJI["star"])
        kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
        kb.adjust(1)
        text = (
            f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет! Я бот для проведения ивентов и случайной выдачи людям подарков за активность в чате / группе.\n\n'
            "Здесь ты можешь купить подписку, следить за ивентами, создавать их и управлять. "
            "Бот может быть недоработан если случится баг или проблема напишите в поддержку ниже:\n\n"
            "(Скоро будет бесплатный доступ при набирании пост. спонсоров)"
        )
        return text, kb.as_markup()

    kb.button(text="Создать ивент", callback_data="create_event", icon_custom_emoji_id="2771729411409068802")
    kb.button(text="Мои ивенты", callback_data="my_events", icon_custom_emoji_id=config.MY_EVENTS_STICKER)
    kb.button(text="Моя подписка", callback_data="my_sub", icon_custom_emoji_id="5870555357285996974")
    if access["has_sub"] and not is_owner(user_id) and not db.is_forever(access.get("expires_at")):
        kb.button(text="Продлить подписку", callback_data="extend_sub", icon_custom_emoji_id=config.EMOJI["gem"])
    kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")

    if admin:
        kb.button(text="Админ-панель", callback_data="admin_panel")
    kb.adjust(1)

    if is_owner(user_id):
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: Бесконечно (Owner)'
    elif db.is_forever(access.get("expires_at")):
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: Бесконечно'
    elif access.get("frozen"):
        text = (
            f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> '
            f"Привет {username} твоя подписка заморожена {frozen_emoji()}"
        )
    else:
        parsed = db.parse_expiry(access["expires_at"])
        hours_total = math.ceil((parsed - db.utcnow()).total_seconds() / 3600) if parsed else 0
        days, hours = divmod(max(hours_total, 0), 24)
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: {days} дней {hours} часов'

    return text, kb.as_markup()


@dp.message(F.chat.type == "private", CommandStart())
async def start_private(message: types.Message):
    user_id = message.from_user.id
    username = f"@{message.from_user.username}" if message.from_user.username else message.from_user.first_name
    try:
        db.register_user(user_id, message.from_user.username or message.from_user.first_name)
    except Exception as e:
        log.exception("start register_user failed: %s", e)
    try:
        text, markup = main_menu(user_id, username)
        await message.answer(text, reply_markup=markup, parse_mode="HTML")
    except Exception as e:
        log.exception("start_private send failed: %s", e)
        try:
            await message.answer(
                "Привет! Бот на связи. Не удалось открыть меню, попробуй ещё раз."
            )
        except Exception as e2:
            log.exception("start_private fallback failed: %s", e2)


def _norm_wassup(text: str) -> str:
    """Нормализуем: регистр, лишние пробелы, пунктуация по краям."""
    value = re.sub(r"\s+", " ", (text or "").strip().lower())
    return value.strip(".,!?…\"'()[]{}:;").strip()


WASSUP_RE = re.compile(r"\b(wassup|вассап|васап|wasap|wasup|вацап)\b", re.IGNORECASE)


def is_wassup_message(message: types.Message) -> bool:
    text = message.text or ""
    return bool(_norm_wassup(text) in WASSUP_WORDS or WASSUP_RE.search(text))


@dp.message(is_wassup_message)
async def wassup_sticker(message: types.Message):
    """На «васап»/wassup и похожие — только стикер (ID 3367605608968383893), без текста. Работает в личке и в группах."""
    chat_id = message.chat.id
    sent = False
    # 1) Локальный файл самого стикера 3367605608968383893 (.tgs) — надёжнее всего для sendSticker.
    try:
        await message.answer_sticker(sticker=FSInputFile(config.WASSUP_STICKER_PATH))
        sent = True
    except Exception as e:
        log.warning(f"wassup local sticker {chat_id}: {e}")
    # 2) Если файла нет — пробуем по ID стикера.
    if not sent:
        try:
            await message.answer_sticker(sticker=config.WASSUP_STICKER)
            sent = True
        except Exception as e:
            log.warning(f"wassup sticker id {chat_id}: {e}")
    # 3) Если sendSticker не сработал — хотя бы покажем тот же TGP-стикер как эмодзи, но без лишнего текста.
    if not sent:
        try:
            await message.answer(
                f'<tg-emoji emoji-id="{config.WASSUP_STICKER}">👻</tg-emoji>',
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning(f"wassup emoji fallback {chat_id}: {e}")


async def tcp_ping(host: str, port: int, timeout: float = 2.0):
    """Измеряем задержку до хоста через TCP — без внешних утилит и зависимостей."""
    started = time.perf_counter()
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return (time.perf_counter() - started) * 1000
    except Exception:
        return None


def host_resources_text() -> str:
    parts = []
    try:
        parts.append(f"CPU load <b>{os.getloadavg()[0]:.2f}</b>")
    except Exception:
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                key, value = line.split(":", 1)
                info[key] = float(value.strip().split()[0])
        total = info.get("MemTotal", 0)
        available = info.get("MemAvailable", info.get("MemFree", 0))
        if total:
            used = total - available
            parts.append(
                f"RAM <b>{used // 1024:.0f}/{total // 1024:.0f} МБ</b> "
                f"(<b>{used / total * 100:.0f}%</b>)"
            )
    except Exception:
        pass
    return " · ".join(parts) if parts else "нет данных"


@dp.message(Command("ping"))
async def ping_cmd(message: types.Message):
    """Подробный пинг: API, БД, бот-хост и сам процесс."""
    lines = [f'{emoji("star")} <b>Понг!</b>']

    api_ms = None
    try:
        started = time.perf_counter()
        await bot.get_me()
        api_ms = (time.perf_counter() - started) * 1000
        lines.append(f"🌐 StaticGram API: <b>{api_ms:.0f} мс</b>")
    except Exception as e:
        lines.append(f"🌐 StaticGram API: <b>ошибка</b> (<code>{html.escape(str(e))}</code>)")

    try:
        db_ms = db.ping()
        lines.append(f"🗄️ База данных: <b>{db_ms:.0f} мс</b>")
    except Exception as e:
        lines.append(f"🗄️ База данных: <b>ошибка</b> (<code>{html.escape(str(e))}</code>)")

    cf_ms, google_ms = await asyncio.gather(
        tcp_ping("1.1.1.1", 53),
        tcp_ping("8.8.8.8", 53),
    )
    fmt_ping = lambda value: f"{value:.0f} мс" if value is not None else "нет ответа"
    lines.append(
        f"📡 Пинг хоста: Cloudflare <b>{fmt_ping(cf_ms)}</b> · "
        f"Google <b>{fmt_ping(google_ms)}</b>"
    )

    uptime_min = (time.monotonic() - _HOST_STARTED_AT) / 60
    try:
        host_name = socket.gethostname()
    except Exception:
        host_name = "неизвестно"
    lines.append(f"🏷️ Узел: <b>{html.escape(host_name)}</b> · состояние: <b>✅ онлайн</b>")
    lines.append(f"🖥️ Хост бота: <b>{platform.system()} {platform.release()}</b>")
    lines.append(f"🐍 Python: <b>{platform.python_version()}</b>")
    lines.append(f"⏱️ Аптайм процесса: <b>{uptime_min:.1f} мин</b>")
    lines.append(f"📊 Ресурсы: {host_resources_text()}")
    disk = shutil.disk_usage('.')
    lines.append(
        f"💾 Диск: <b>{disk.free // (1024**3)} ГБ свободно</b> "
        f"из {disk.total // (1024**3)} ГБ"
    )
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    lines.append(
        f"🕒 Время хоста: <b>{now_utc:%H:%M:%S} UTC</b> / "
        f"<b>{now_utc + datetime.timedelta(hours=3):%H:%M:%S} МСК</b>"
    )

    await message.answer("\n".join(lines), parse_mode="HTML")


async def botinfo_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(BOTINFO_CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator", "owner")
    except Exception as e:
        log.warning("botinfo membership check %s: %s", user_id, e)
        return False


def botinfo_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Подписаться на @botinfo", url="https://staticgram.top/botinfo", icon_custom_emoji_id=config.EMOJI["bell"])
    kb.button(text="Я подписался — проверить", callback_data="check_botinfo_sub", icon_custom_emoji_id=config.EMOJI["allow"])
    kb.adjust(1)
    return kb.as_markup()


async def _grant_test_sub(cb: types.CallbackQuery):
    user_id = cb.from_user.id
    if has_active_sub(user_id):
        await safe_answer(cb, "У вас уже есть активная подписка!", show_alert=True)
        return
    if ever_had_sub(user_id):
        await safe_answer(cb, "Вы уже брали подписку ранее!", show_alert=True)
        return
    username = cb.from_user.username or cb.from_user.first_name
    new_exp = db.expiry_after_days(1)
    db.set_subscription(user_id, username, new_exp, "Тестовая")
    db.register_user(user_id, username)
    await safe_answer(cb, "✅ Вам выдана тестовая подписка на 1 день!", show_alert=True)
    text, markup = main_menu(user_id, f"@{username}" if cb.from_user.username else username)
    # Редактируем то же сообщение, а не удаляем его — иначе ответ может не дойти.
    await show_step(cb, text, markup)


@dp.callback_query(F.data == "get_test_sub")
async def get_test_sub_cb(cb: types.CallbackQuery):
    # Проверку подписки на канал больше не требуем — тестовая выдаётся сразу.
    await _grant_test_sub(cb)


@dp.callback_query(F.data == "check_botinfo_sub")
async def check_botinfo_sub_cb(cb: types.CallbackQuery):
    # Старая кнопка оставлена для совместимости: проверка больше не нужна.
    await _grant_test_sub(cb)


@dp.callback_query(F.data == "extend_sub")
async def extend_sub_cb(cb: types.CallbackQuery, state: FSMContext):
    await safe_answer(cb)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="Продлить себе", callback_data="pay_self:extend", icon_custom_emoji_id=config.EMOJI["gem"])
    kb.button(text="Продлить другому (@Username)", callback_data="sub_other:extend",
              icon_custom_emoji_id=config.EMOJI["star"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    await show_step(cb, f'{emoji("gem")} <b>Продление подписки</b>\n\nКому продлить?', kb.as_markup())


@dp.callback_query(F.data == "pay_self:extend")
async def pay_self_cb(cb: types.CallbackQuery, state: FSMContext):
    await safe_answer(cb)
    await state.clear()
    await show_step(cb, f'{emoji("gem")} <b>Продлить себе</b>\n\nВыбери срок:', tariff_keyboard(0))


@dp.callback_query(F.data.startswith("sub_other:"))
async def sub_other_cb(cb: types.CallbackQuery, state: FSMContext):
    await safe_answer(cb)
    await state.update_data(sub_mode=cb.data.split(":", 1)[1])
    await state.set_state(SubForm.waiting_target_username)
    await show_step(
        cb,
        f'{emoji("star")} <b>Покупка для другого</b>\n\n'
        "Введи @Username получателя. Пользователь должен был хотя бы раз написать боту /start.",
        back_keyboard("back_to_main"),
    )


@dp.message(SubForm.waiting_target_username, F.text)
async def sub_target_username(message: types.Message, state: FSMContext):
    try:
        uid, uname = db.find_user_by_identity(message.text)
    except ValueError as e:
        await message.answer(f"❌ {e}", reply_markup=back_keyboard("back_to_main"))
        return
    await state.clear()
    await message.answer(
        f"Получатель: <b>{html.escape(uname)}</b> (ID: <code>{uid}</code>).\nВыбери срок:",
        parse_mode="HTML", reply_markup=tariff_keyboard(uid),
    )


@dp.callback_query(F.data == "my_sub")
async def my_sub_cb(cb: types.CallbackQuery):
    user_id = cb.from_user.id
    sub = db.get_subscription(user_id)
    if not sub and is_owner(user_id):
        db.ensure_owner_subscription(user_id)
        sub = db.get_subscription(user_id)

    if not is_admin(user_id) and (not sub or not has_active_sub(user_id)):
        await safe_answer(cb, "У вас нет активной подписки!", show_alert=True)
        return
    if not sub:
        await safe_answer(cb, "У вас нет активной подписки!", show_alert=True)
        return
        
    days, hours = db.get_subscription_time_left(user_id)
    exp_date = sub_until(sub[2])
    sub_type = sub[3]
    frozen = db.subscriptions_frozen()

    if is_owner(user_id) or db.is_forever(sub[2]):
        sub_type = "Owner" if is_owner(user_id) else sub_type
        exp_date = "Бесконечно"
        days = "∞"
        hours = ""
    elif frozen:
        exp_date = f"заморожена ❄️ (после разморозки — {exp_date})"

    await safe_answer(cb, 
        f"💎 Ваша подписка\n"
        f"Тип подписки: {sub_type}\n"
        f"Осталось: {days} дней {hours} часов\n"
        f"Действует до: {exp_date}",
        show_alert=True
    )


@dp.callback_query(F.data == "back_to_main")
async def back_to_main_cb(cb: types.CallbackQuery, state: FSMContext):
    await safe_answer(cb)
    await state.clear()

    user_id = cb.from_user.id
    username = f"@{cb.from_user.username}" if cb.from_user.username else cb.from_user.first_name

    # Возвращаемся в то же меню, что и при /start: без подписки — магазин,
    # с подпиской — создание ивентов. Раньше здесь всегда было меню подписчика.
    text, markup = main_menu(user_id, username)
    await show_step(cb, text, markup)


@dp.callback_query(F.data == "create_event")
async def create_event_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    if events_banned() and not is_owner(cb.from_user.id):
        await show_creation_error(cb, EVENT_BAN_TEXT)
        return
    await safe_answer(cb)
    await state.clear()
    await state.set_state(EventForm.choosing_type)
    await show_step(cb, f'{emoji("gear")} <b>Создание ивента</b>\n\nВыбери тип ивента:', event_type_keyboard())


@dp.callback_query(F.data == "back_to_events")
async def back_to_events_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    await show_step(cb, f'{emoji("gear")} <b>Создание ивента</b>\n\nВыбери тип ивента:', event_type_keyboard())


@dp.callback_query(F.data == "event_type:bump")
async def event_type_bump_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    await state.update_data(event_type="bump")
    await state.set_state(EventForm.choosing_time)
    await show_step(cb, f'{emoji("crown")} <b>Перебитие</b>\n\nВыбери длительность удержания:', time_keyboard())


@dp.callback_query(F.data == "event_type:gift")
async def event_type_gift_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    await state.clear()
    await state.update_data(event_type="gift")
    await state.set_state(EventForm.entering_chance)
    await show_step(
        cb,
        f'{emoji("gift")} <b>Подарок за актив в чате</b>\n\n'
        f'{emoji("question")} Введите шанс получения приза в процентах (например, 5):',
        back_keyboard("back_to_events"),
    )


@dp.message(EventForm.entering_chance, F.text)
async def process_chance(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    raw = message.text.strip().replace(",", ".")
    try:
        chance = float(raw)
    except ValueError:
        chance = -1
    if not (0 < chance <= 100):
        await message.answer(
            f'{emoji("question")} Введи число от 0 до 100 (например, 5 = 5%):',
            reply_markup=back_keyboard("back_to_events"), parse_mode="HTML",
        )
        return
    await state.update_data(chance=chance)
    await state.set_state(EventForm.choosing_group)
    try:
        markup = await groups_keyboard(message.from_user.id)
    except Exception as e:
        log.exception(f"groups_keyboard: {e}")
        await message.answer(f"⚠️ Не удалось загрузить список групп: <code>{html.escape(str(e))}</code>", reply_markup=back_keyboard("back_to_events"), parse_mode="HTML")
        return
    await message.answer("Выбери группу, где будет проходить ивент:", reply_markup=markup)


@dp.message(EventForm.entering_gift_text, F.text)
async def process_gift_text(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    await state.update_data(event_text=message.text.strip())
    gift_data = await state.get_data()
    await state.set_state(EventForm.entering_exceptions)
    await message.answer(
        f'{emoji("gift")} <b>Подарок за актив в чате</b>\n'
        f"Шанс приза: <b>{gift_data.get('chance') or 0:g}%</b>\n\n"
        f"{exceptions_prompt()}",
        reply_markup=exceptions_keyboard(),
        parse_mode="HTML",
    )


@dp.message(EventForm.entering_exceptions, F.text)
async def process_exceptions(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    data = await state.get_data()
    allowed = parse_allowed_users(message.text)
    log.info(f"exceptions input: user={message.from_user.id} count={len(allowed)}")
    await state.update_data(allowed_users=allowed)
    await state.set_state(EventForm.choosing_publish)
    text, markup = publish_choice_view(data)
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(EventForm.entering_exceptions, F.data == "exceptions_skip")
async def exceptions_skip_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    data = await state.get_data()
    await state.update_data(allowed_users=[])
    await state.set_state(EventForm.choosing_publish)
    text, markup = publish_choice_view(data)
    await show_step(cb, text, markup)


@dp.callback_query(F.data == "gift_publish:now")
async def gift_publish_now_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    data = await state.get_data()
    if is_owner(cb.from_user.id) and not await owner_chat_allowed(cb.from_user.id, data["chat_id"]):
        await state.clear()
        await safe_answer(cb, "❌ Это не ваш канал. Публикация ивента запрещена.", show_alert=True)
        return
    await safe_answer(cb)
    reason = creation_block_reason(cb.from_user.id, data["chat_id"], "gift")
    if reason:
        await state.clear()
        await show_creation_error(cb, reason, answered=True)
        return
    await state.clear()
    event_id = db.upsert_event(
        data["chat_id"], 0, data["event_text"],
        creator_id=cb.from_user.id, event_type="gift",
        chance=data["chance"], publish_at=None, allowed_users=data.get("allowed_users") or [],
    )
    try:
        await bot.send_message(
            data["chat_id"],
            f'{emoji("bell")} {data["event_text"]}',
            parse_mode="HTML",
        )
    except Exception as e:
        db.deactivate_event(data["chat_id"], event_id=event_id)
        await show_step(cb, f'⚠️ Не удалось опубликовать: <code>{html.escape(str(e))}</code>', back_keyboard("back_to_main"))
        return

    await send_event_controls(
        cb.from_user.id, data["chat_id"], "gift",
        chance=data["chance"], chat_title=data.get("chat_title"), event_id=event_id,
    )
    await show_step(
        cb,
        f'✅ Ивент опубликован в <b>{data.get("chat_title", data["chat_id"])}</b>\n'
        f'Шанс приза: <b>{data["chance"]:g}%</b>\nУправление — в личке бота.',
        back_keyboard("back_to_main"),
    )


@dp.callback_query(F.data == "gift_publish:later")
async def gift_publish_later_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    await state.set_state(EventForm.choosing_publish)
    await show_step(cb, "Через сколько минут опубликовать ивент?", publish_delay_keyboard("gift_delay"))


@dp.callback_query(F.data.startswith("gift_delay:"))
async def gift_delay_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    value = cb.data.split(":", 1)[1]
    if value == "custom":
        await state.set_state(EventForm.entering_delay)
        await show_step(cb, "Введи число минут до публикации (целое число, больше 0):", back_keyboard("back_to_events"))
        return
    await _schedule_gift(cb, state, int(value))


@dp.message(EventForm.entering_delay, F.text)
async def process_delay(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("Нужно целое число минут больше 0:", reply_markup=back_keyboard("back_to_events"))
        return
    data = await state.get_data()
    if data.get("event_type") == "bump":
        await _schedule_bump(message, state, int(raw))
    else:
        await _schedule_gift(message, state, int(raw))


async def _schedule_bump(source, state: FSMContext, minutes: int):
    data = await state.get_data()
    reason = creation_block_reason(source.from_user.id, data["chat_id"], "bump")
    if reason:
        await state.clear()
        await show_creation_error(source, reason, answered=isinstance(source, types.CallbackQuery))
        return
    await state.clear()
    publish_at = time.time() + minutes * 60
    event_id = db.upsert_event(
        data["chat_id"], data["hold_seconds"], data["event_text"],
        creator_id=source.from_user.id, event_type="bump", publish_at=publish_at,
        allowed_users=data.get("allowed_users") or [],
    )
    await send_event_controls(
        source.from_user.id, data["chat_id"], "bump",
        hold_seconds=data["hold_seconds"], chat_title=data.get("chat_title"), event_id=event_id,
    )
    when = msk_time(time.time() + minutes * 60)
    text = (
        f'✅ Ивент запланирован на <b>{when}</b> (через {minutes} мин).\n'
        f"Длительность: <b>{fmt_seconds(data['hold_seconds'])}</b>\n"
        "Сообщение появится в группе само. Управление — в этой личке."
    )
    markup = back_keyboard("back_to_main")
    if isinstance(source, types.CallbackQuery):
        await show_step(source, text, markup)
    else:
        await source.answer(text, reply_markup=markup, parse_mode="HTML")


async def _schedule_gift(source, state: FSMContext, minutes: int):
    data = await state.get_data()
    reason = creation_block_reason(source.from_user.id, data["chat_id"], "gift")
    if reason:
        await state.clear()
        await show_creation_error(source, reason, answered=isinstance(source, types.CallbackQuery))
        return
    await state.clear()
    publish_at = time.time() + minutes * 60
    event_id = db.upsert_event(
        data["chat_id"], 0, data["event_text"],
        creator_id=source.from_user.id, event_type="gift",
        chance=data["chance"], publish_at=publish_at, allowed_users=data.get("allowed_users") or [],
    )
    await send_event_controls(
        source.from_user.id, data["chat_id"], "gift",
        chance=data["chance"], chat_title=data.get("chat_title"), event_id=event_id,
    )
    when = msk_time(time.time() + minutes * 60)
    text = (
        f'✅ Ивент запланирован на <b>{when}</b> (через {minutes} мин).\n'
        f"Сообщение появится в группе само. Управление — в этой личке."
    )
    markup = back_keyboard("back_to_main")
    if isinstance(source, types.CallbackQuery):
        # callback уже отвечен в gift_delay_cb
        await show_step(source, text, markup)
    else:
        await source.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data.startswith("time:"))
async def choose_time(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    # Отвечаем на нажатие сразу, иначе StaticGram/Telegram «залипает» кнопка.
    await safe_answer(cb)

    value = cb.data.split(":", 1)[1]
    if value == "custom":
        await state.set_state(EventForm.entering_custom_time)
        await show_step(cb, "Введи длительность в <b>секундах</b> (минимум 5):", back_keyboard("back_to_events"))
        return

    await state.update_data(hold_seconds=int(value))
    await state.set_state(EventForm.choosing_group)
    try:
        markup = await groups_keyboard(cb.from_user.id)
    except Exception as e:
        log.exception(f"groups_keyboard: {e}")
        await show_step(cb, f"⚠️ Не удалось загрузить список групп: <code>{html.escape(str(e))}</code>", back_keyboard("back_to_events"))
        return
    await show_step(cb, "Выбери группу, где будет проходить ивент:", markup)


@dp.message(EventForm.entering_custom_time, F.text)
async def custom_time(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    txt = message.text.strip()
    if not txt.isdigit() or int(txt) < 5:
        await message.answer("Введи число секунд (минимум 5):", reply_markup=back_keyboard("back_to_events"))
        return
    await state.update_data(hold_seconds=int(txt))
    await state.set_state(EventForm.choosing_group)
    try:
        markup = await groups_keyboard(message.from_user.id)
    except Exception as e:
        log.exception(f"groups_keyboard: {e}")
        await message.answer(f"⚠️ Не удалось загрузить список групп: <code>{html.escape(str(e))}</code>", reply_markup=back_keyboard("back_to_events"), parse_mode="HTML")
        return
    await message.answer("Выбери группу, где будет проходить ивент:", reply_markup=markup)


@dp.callback_query(EventForm.choosing_group, F.data.startswith("grp:"))
async def group_chosen(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        return
    chat_id = int(cb.data.split(":")[1])

    if is_owner(cb.from_user.id) or not is_admin(cb.from_user.id):
        check_id = config.OWNER_ID if is_owner(cb.from_user.id) else cb.from_user.id
        try:
            member = await bot.get_chat_member(chat_id, check_id)
            if member.status not in ("administrator", "creator"):
                msg = ("❌ Это не ваш канал. Ивенты можно создавать только там, "
                       "где вы admin/creator." if is_owner(cb.from_user.id)
                       else "❌ Вы не являетесь администратором этой группы!")
                await safe_answer(cb, msg, show_alert=True)
                return
        except Exception as e:
            await safe_answer(cb, f"❌ Ошибка проверки прав: {e}", show_alert=True)
            return
    await safe_answer(cb)

    try:
        chat = await bot.get_chat(chat_id)
        chat_title = chat.title or str(chat_id)
    except:
        chat_title = str(chat_id)
        
    pending = await state.get_data()
    reason = creation_block_reason(cb.from_user.id, chat_id, pending.get("event_type", "bump"))
    if reason:
        await show_creation_error(cb, reason, answered=True)
        return
    await state.update_data(chat_id=chat_id, chat_title=chat_title)
    data = await state.get_data()
    if data.get("event_type") == "gift":
        await state.set_state(EventForm.entering_gift_text)
        prompt = f"Группа выбрана: <b>{chat_title}</b>\n\nТеперь пришли <b>сообщение для ивента</b>:"
    else:
        await state.set_state(EventForm.entering_text)
        prompt = f"Группа выбрана: <b>{chat_title}</b>\n\nТеперь пришли <b>текст ивента</b>:"
    await show_step(cb, prompt, back_keyboard("back_to_events"))


@dp.message(EventForm.entering_text, F.text)
async def finalize_event(message: types.Message, state: FSMContext):
    if not await ensure_creation_access(message, state):
        return
    data = await state.get_data()
    await state.update_data(event_text=message.text.strip())
    await state.set_state(EventForm.entering_exceptions)
    await message.answer(
        f'{emoji("crown")} <b>Перебитие</b>\n'
        f"Длительность: <b>{fmt_seconds(data['hold_seconds'])}</b>\n\n"
        f"{exceptions_prompt()}",
        reply_markup=exceptions_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "bump_publish:now")
async def bump_publish_now_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    data = await state.get_data()
    if is_owner(cb.from_user.id) and not await owner_chat_allowed(cb.from_user.id, data["chat_id"]):
        await state.clear()
        await safe_answer(cb, "❌ Это не ваш канал. Публикация ивента запрещена.", show_alert=True)
        return
    await safe_answer(cb)
    reason = creation_block_reason(cb.from_user.id, data["chat_id"], "bump")
    if reason:
        await state.clear()
        await show_creation_error(cb, reason, answered=True)
        return
    await state.clear()
    event_id = db.upsert_event(
        data["chat_id"], data["hold_seconds"], data["event_text"],
        creator_id=cb.from_user.id, event_type="bump", allowed_users=data.get("allowed_users") or [],
    )
    try:
        await bot.send_message(data["chat_id"], data["event_text"], parse_mode="HTML")
    except Exception as e:
        db.deactivate_event(data["chat_id"], event_id=event_id)
        await show_step(
            cb,
            f'⚠️ Не удалось опубликовать: <code>{html.escape(str(e))}</code>',
            back_keyboard("back_to_main"),
        )
        return
    await send_event_controls(
        cb.from_user.id, data["chat_id"], "bump",
        hold_seconds=data["hold_seconds"], chat_title=data.get("chat_title"), event_id=event_id,
    )
    await show_step(
        cb,
        f'✅ Ивент опубликован в <b>{data.get("chat_title", data["chat_id"])}</b>\n'
        f"Длительность: <b>{fmt_seconds(data['hold_seconds'])}</b>\nУправление — в личке бота.",
        back_keyboard("back_to_main"),
    )


@dp.callback_query(F.data == "bump_publish:later")
async def bump_publish_later_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    await state.set_state(EventForm.choosing_publish)
    await show_step(cb, "Через сколько минут опубликовать ивент?", publish_delay_keyboard("bump_delay"))


@dp.callback_query(F.data.startswith("bump_delay:"))
async def bump_delay_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await safe_answer(cb, "У вас нет подписки!", show_alert=True)
        return
    await safe_answer(cb)
    value = cb.data.split(":", 1)[1]
    if value == "custom":
        await state.set_state(EventForm.entering_delay)
        await show_step(cb, "Введи число минут до публикации (целое число, больше 0):", back_keyboard("back_to_events"))
        return
    await _schedule_bump(cb, state, int(value))


@dp.callback_query(F.data == "noop")
async def noop_cb(cb: types.CallbackQuery):
    await safe_answer(cb, "Сначала добавь бота в группу (и дай ему админку)!", show_alert=True)


# --- МОИ ИВЕНТЫ ---
@dp.callback_query(F.data == "my_events")
async def my_events_cb(cb: types.CallbackQuery, state: FSMContext):
    await safe_answer(cb)
    await state.clear()
    events = db.get_user_events(cb.from_user.id, include_all=False)
    kb = InlineKeyboardBuilder()
    if not events:
        text = f'{emoji("gear")} <b>Мои ивенты</b>\n\nАктивных и запланированных ивентов нет.'
    else:
        text = f'{emoji("gear")} <b>Мои ивенты</b>\n\nНажми на номер, чтобы открыть управление:'
        for ev in events:
            label = "⏳" if ev.get("publish_at") and not ev["active"] else "✅"
            kb.button(text=f"{label} Ивент #{ev['id']}", callback_data=f"my_event:{ev['id']}")
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id=BACK_STICKER)
    kb.adjust(1)
    await show_step(cb, text, kb.as_markup())


@dp.callback_query(F.data == "back_to_my_events")
async def back_to_my_events_cb(cb: types.CallbackQuery, state: FSMContext):
    # CallbackQuery — frozen pydantic-модель: data нельзя менять in-place.
    await my_events_cb(cb.model_copy(update={"data": "my_events"}), state)


async def open_event_controls(cb: types.CallbackQuery, ref: int, back_data: str):
    event = get_event_by_ref(ref)
    if not event or not can_manage_event(cb.from_user.id, event):
        await safe_answer(cb, "Ивент не найден или нет прав.", show_alert=True)
        return
    await show_step(
        cb,
        f'{emoji("gear")} <b>Ивент #{event["id"]}</b>\n'
        f"Управление отправлено в личку бота.",
        back_keyboard(back_data),
    )
    await send_event_controls(
        cb.from_user.id, event["chat_id"], event["event_type"],
        hold_seconds=event.get("hold_seconds") or 0,
        chance=event.get("chance") or 0,
        event_id=event["id"],
        back_data=back_data,
    )


@dp.callback_query(F.data.startswith("my_event:"))
async def my_event_cb(cb: types.CallbackQuery):
    await safe_answer(cb)
    await open_event_controls(cb, int(cb.data.split(":")[1]), "back_to_my_events")


@dp.callback_query(F.data.startswith("admin_event:"))
async def admin_event_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await open_event_controls(cb, int(cb.data.split(":")[1]), "back_to_admin_events")


# --- УПРАВЛЕНИЕ ИВЕНТОМ (ТОЛЬКО В ЛИЧКЕ БОТА) ---
@dp.callback_query(F.data.startswith("event_cancel:"))
async def event_cancel_cb(cb: types.CallbackQuery):
    ref = int(cb.data.split(":")[1])
    event = get_event_by_ref(ref)
    if not can_manage_event(cb.from_user.id, event):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    await cb.message.edit_text(
        f'🛑 <b>Отменить Ивент #{event["id"]}?</b>\nПобедитель и прогресс будут сброшены.',
        parse_mode="HTML",
        reply_markup=confirm_keyboard(f"event_cancel_yes:{event['id']}", "event_cancel_no", "Да, отменить"),
    )


@dp.callback_query(F.data.startswith("event_cancel_yes:"))
async def event_cancel_yes_cb(cb: types.CallbackQuery):
    ref = int(cb.data.split(":")[1])
    event = get_event_by_ref(ref)
    if not can_manage_event(cb.from_user.id, event):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    await safe_answer(cb)
    db.deactivate_event(event["chat_id"], event["id"])
    await cb.message.edit_text(
        "🛑 <b>Ивент отменён.</b>\n\nЧтобы запустить новый, нажми «Назад».",
        reply_markup=back_keyboard("back_to_my_events"), parse_mode="HTML",
    )


@dp.callback_query(F.data == "event_cancel_no")
async def event_cancel_no_cb(cb: types.CallbackQuery):
    await safe_answer(cb, "Отмена — ивент работает.")
    await cb.message.edit_text(
        "Ивент не отменён.", reply_markup=back_keyboard("back_to_my_events"),
    )


@dp.callback_query(F.data.startswith("event_restart:"))
async def event_restart_cb(cb: types.CallbackQuery):
    ref = int(cb.data.split(":")[1])
    event = get_event_by_ref(ref)
    if not can_manage_event(cb.from_user.id, event):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    if not event:
        await safe_answer(cb, "Ивент не найден.", show_alert=True)
        return
    if not await owner_chat_allowed(cb.from_user.id, event["chat_id"]):
        await safe_answer(cb, "❌ Это не ваш канал. Перезапуск ивента запрещён.", show_alert=True)
        return
    # При глобальном бане можно перезапустить текущий ивент, но не создавать новый.
    allow_ban = bool(event["active"] or event.get("publish_at"))
    reason = creation_block_reason(
        cb.from_user.id, event["chat_id"], event["event_type"],
        ignore_event_id=event["id"], allow_ban=allow_ban,
    )
    if reason:
        await show_creation_error(cb, reason)
        return
    await safe_answer(cb)

    # Старая строка должна стать неактивной: иначе в чате останутся два активных ивента.
    db.deactivate_event(event["chat_id"], event["id"])
    event_id = db.upsert_event(
        event["chat_id"], event["hold_seconds"], event["event_text"],
        creator_id=event.get("creator_id") or cb.from_user.id,
        event_type=event["event_type"], chance=event["chance"],
        allowed_users=event.get("allowed_users") or [],
    )
    prefix = emoji("bell") if event["event_type"] == "gift" else ""
    try:
        await bot.send_message(event["chat_id"], f"{prefix} {event['event_text']}".strip(), parse_mode="HTML")
    except Exception as e:
        db.deactivate_event(event["chat_id"], event_id)
        await safe_answer(cb, f"Не удалось перезапустить: {e}", show_alert=True)
        return

    await send_event_controls(
        cb.from_user.id, event["chat_id"], event["event_type"],
        hold_seconds=event["hold_seconds"], chance=event["chance"], event_id=event_id,
    )
    await cb.message.edit_text(
        f"📢 <b>Ивент #{event_id} перезапущен!</b>\nПанель управления отправлена в личку.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[]), parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("event_status:"))
async def event_status_cb(cb: types.CallbackQuery):
    ref = int(cb.data.split(":")[1])
    event = get_event_by_ref(ref)
    if not can_manage_event(cb.from_user.id, event):
        await safe_answer(cb, "У вас нет прав!", show_alert=True)
        return
    if not event or not event["active"]:
        if event and event.get("publish_at"):
            when = msk_time(event["publish_at"])
            text = f"⏳ Статус: ивент запланирован на {when}."
        else:
            text = "🛑 Статус: ивент неактивен."
    elif event["event_type"] == "gift":
        text = (
            f"✅ Статус: активен\n"
            f"🎁 Шанс приза: {event['chance']:g}%\n"
            f"Выдач подарков: {len(event['notified'])}\n"
            f"Работает до отмены."
        )
    elif event["leader_id"]:
        left = db.remaining_seconds(event)
        time_str = f"{left // 60} мин {left % 60} сек" if left >= 60 else f"{left} сек"
        text = (
            f"✅ Статус: активен\n"
            f"⏳ Осталось: {time_str}\n"
            f"👑 Лидер: {event['leader_name']}"
        )
    else:
        text = "✅ Статус: активен (ожидание первого сообщения)"

    await safe_answer(cb, text[:200], show_alert=True)


# --- ЛОГИКА ПЕРЕБИВА В ГРУППЕ ---
ACTIVITY_REACTION = "🔥"


async def react_to_activity(message: types.Message):
    """Ставим реакцию на сообщение, которое забрало лидерство в перебиве."""
    try:
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji=ACTIVITY_REACTION)],
        )
    except Exception as e:
        # Реакция — cosmetic: если StaticGram её не поддерживает, ивент всё равно работает.
        log.debug(
            "set reaction %s/%s: %s",
            message.chat.id, getattr(message, "message_id", None), e,
        )


@dp.message(F.chat.type == "private", F.text)
async def private_text_without_state(message: types.Message, state: FSMContext):
    """Не оставляем текст без ответа, если шаг диалога потерялся."""
    if (message.text or "").startswith("/"):
        return
    log.info("private text without active state: form input ignored")
    await message.answer(
        "Не понял сообщение. Открой меню и начни заново — /start",
        reply_markup=main_menu_keyboard(),
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: types.Message):
    if message.from_user is None or message.from_user.is_bot:
        return
    if message.new_chat_members or message.left_chat_member:
        return
    activity = any(
        getattr(message, field, None)
        for field in (
            "text", "caption", "photo", "sticker", "video", "video_note",
            "animation", "document", "voice", "audio", "dice", "location",
            "contact", "poll",
        )
    )
    if not activity:
        return
    if message.text:
        system_words = ["вступил", "вступила", "присоединился", "присоединилась", "вошел", "вошла", "приглашению", "добавил", "добавила"]
        text_lower = message.text.lower()
        if any(word in text_lower for word in system_words):
            return
        # Команды в группах не считаются активностью и не должны менять лидера.
        if text_lower.startswith("/"):
            return

    events = db.get_active_events_for_chat(message.chat.id)
    if not events:
        return

    user = message.from_user
    name = mention(user)
    winner_name = f"@{user.username}" if user.username else user.first_name

    for event in events:
        # Исключения — это блоклист: на сообщения этих людей бот не реагирует.
        if is_event_excluded(event, user):
            continue

        if event["event_type"] == "gift":
            # Шанс проверяется при КАЖДОМ сообщении, повторные победы разрешены.
            chance = float(event["chance"] or 0)
            roll = random.random() * 100
            won = roll < chance
            log.info(
                "Gift roll event=%s chat=%s user=%s chance=%s%% roll=%.4f result=%s",
                event["id"], message.chat.id, user.id, chance, roll, "WIN" if won else "MISS",
            )
            if won:
                db.record_gift_win(message.chat.id, user.id, event_id=event["id"])
                await message.answer(
                    f'{emoji("gift")} {html.escape(winner_name)} выиграл(а) подарок '
                    "за актив в чате! (Вам выдадут его админы)",
                    parse_mode="HTML",
                )
            continue

        if event["leader_id"] is not None and user.id == event["leader_id"]:
            continue

        now = time.time()
        deadline = now + event["hold_seconds"]
        db.set_leader(message.chat.id, user.id, name, deadline,
                      leader_since=now, event_id=event["id"])
        log.info(
            "Новый лидер event=%s в %s: %s, hold=%ss, deadline=%s",
            event["id"], message.chat.id, user.id, event["hold_seconds"], deadline,
        )
        await react_to_activity(message)
        kb = InlineKeyboardBuilder()
        kb.button(text="⏱ Узнать время", callback_data=f"checktime:{event['id']}")
        await message.answer(
            f"{emoji('crown')} Теперь лидерство у {name}!\n"
            f"Держись {fmt_seconds(event['hold_seconds'])}.",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )


# --- ОБРАБОТКА КНОПКИ ВРЕМЕНИ ---
@dp.callback_query(F.data.startswith("checktime:"))
async def check_time_callback(cb: types.CallbackQuery):
    ref = int(cb.data.split(":")[1])
    event = get_event_by_ref(ref)

    if not event or not event["active"] or not event["leader_id"] or not db.effective_deadline(event):
        await safe_answer(cb, "Ивент завершен или лидер еще не определен.", show_alert=True)
        return

    left = db.remaining_seconds(event)

    if left >= 60:
        mins = left // 60
        secs = left % 60
        time_str = f"{mins} мин {secs} сек"
    else:
        time_str = f"{left} сек"

    leader_name = event['leader_name']
    if "<a href=" in leader_name:
        match = re.search(r'>(.*?)</a>', leader_name)
        if match:
            leader_name = f"@{match.group(1)}"
            
    await safe_answer(cb, f"⏳ Осталось {time_str}\n👑 Лидирует: {leader_name}", show_alert=True)


# --- НАПОМИНАНИЯ О КОНЦЕ ПОДПИСКИ ---
async def check_subscription_notifications():
    """Раз в цикл проверяем подписки: за 3 дня, за 1 день и после окончания."""
    if db.subscriptions_frozen():
        return
    today = db.utcnow().date()
    kb = InlineKeyboardBuilder()
    kb.button(text="Купить подписку", callback_data="buy_sub", icon_custom_emoji_id=config.EMOJI["gem"])
    kb.button(text="Главное меню", callback_data="back_to_main", icon_custom_emoji_id="1846679573179567284")
    kb.adjust(1)
    markup = kb.as_markup()

    for user_id, username, expires_at, status in db.get_all_subscriptions():
        if is_owner(user_id):
            continue
        exp_dt = db.parse_expiry(expires_at)
        if not exp_dt:
            continue

        days_left = (exp_dt.date() - today).days
        sent = db.get_subscription_notifications(user_id)
        stage = None
        text = None

        if days_left == 3 and not sent["3d"]:
            stage = "3d"
            text = (
                f"{emoji('warn')} <b>До окончания подписки 3 дня.</b>\n\n"
                "Продлите заранее, чтобы создавать ивенты без перерыва."
            )
        elif days_left == 1 and not sent["1d"]:
            stage = "1d"
            text = (
                f"{emoji('warn')} <b>Подписка заканчивается завтра.</b>\n\n"
                "Продлите сейчас — ивентовая панель останется доступной."
            )
        elif days_left < 0 and not sent["expired"] and sent["1d"]:
            # "1d" уже отправляли — значит это естественное окончание,
            # а не старая запись, доставшаяся после включения уведомлений.
            stage = "expired"
            text = (
                f"{emoji('cross')} <b>Срок подписки истёк.</b>\n\n"
                "Создание ивентов недоступно. Продлите подписку, чтобы вернуть доступ."
            )

        if not stage or not text:
            continue

        await send_sticker_asset(
            user_id, config.SUB_EXPIRY_STICKER_PATH,
            fallback_emoji_id=config.SUB_EXPIRY_STICKER, fallback_text="⏳",
        )
        try:
            await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            log.warning(f"sub expiry message {user_id}: {e}")
        db.mark_subscription_notified(user_id, stage)


# --- ФОНОВЫЙ ТАЙМЕР ---
async def timer_loop():
    last_sub_check = 0.0
    while True:
        await asyncio.sleep(1)
        try:
            now = time.time()

            # Напоминания о подписке — раз в минуту, чтобы не дёргать БД каждую секунду.
            if now - last_sub_check >= 60:
                last_sub_check = now
                await check_subscription_notifications()

            # Отложенная публикация ивентов «Подарок за актив»
            for ev in db.get_scheduled_events():
                if not ev["publish_at"] or ev["publish_at"] > now:
                    continue
                creator_id = ev.get("creator_id")
                if (creator_id and is_owner(creator_id)
                        and not await owner_chat_allowed(creator_id, ev["chat_id"])):
                    db.deactivate_event(ev["chat_id"], event_id=ev["id"])
                    log.info(
                        "Публикация ивента #%s отменена: овнер больше не админ в %s",
                        ev["id"], ev["chat_id"],
                    )
                    try:
                        await bot.send_message(
                            creator_id,
                            "❌ Запланированный ивент отменён: ты больше не "
                            "администратор этой группы.",
                        )
                    except Exception:
                        pass
                    continue
                try:
                    await bot.send_message(
                        ev["chat_id"],
                        (f'{emoji("bell")} {ev["event_text"]}'
                         if ev["event_type"] == "gift" else ev["event_text"]),
                        parse_mode="HTML",
                    )
                except Exception as e:
                    log.warning(f"scheduled publish {ev['chat_id']}: {e}")
                db.publish_event(ev["chat_id"], event_id=ev["id"])
                if ev.get("creator_id"):
                    try:
                        await bot.send_message(
                            ev["creator_id"],
                            f'{emoji("bell")} Запланированный ивент опубликован в группе.',
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

            for ev in db.get_all_active_events():
                if ev["event_type"] != "bump":
                    continue
                if ev["leader_id"] is None:
                    continue
                deadline = db.effective_deadline(ev)
                if not deadline:
                    continue
                left = deadline - now
                notified = set(ev["notified"])

                for t in config.THRESHOLDS:
                    # 60 секунд показываем даже для ивента ровно на минуту,
                    # а 10/9/8/7/6 больше не спамим: отсчёт идёт 5,4,3,2,1.
                    if should_notify_threshold(t, ev["hold_seconds"]) and 0 < left <= t and t not in notified:
                        db.mark_notified(ev["chat_id"], t, event_id=ev["id"])
                        icon = emoji("warn") if t >= 30 else emoji("gem")
                        time_text = f"{t // 60} мин" if t % 60 == 0 else f"{t} сек"
                        # Статусы идут в группу — как и в оригинальной версии бота.
                        try:
                            await bot.send_message(
                                ev["chat_id"],
                                f"{icon} Осталось <b>{time_text}</b>, лидирует {ev['leader_name']}",
                                parse_mode="HTML",
                            )
                        except Exception as e:
                            log.warning(f"threshold send {ev['chat_id']}: {e}")

                if left <= 0:
                    log.info(
                        "Ивент завершён в %s: hold=%ss, deadline=%s, now=%s",
                        ev["chat_id"], ev["hold_seconds"], deadline, now,
                    )
                    try:
                        await bot.send_message(
                            ev["chat_id"],
                            f"{emoji('star')} <b>{ev['leader_name']}</b> продержался "
                            f"{fmt_seconds(ev['hold_seconds'])}! Приз твой! "
                            f"{emoji('gem')}\n\n"
                            f"{emoji('cross')} Ивент завершён.",
                            parse_mode="HTML",
                        )
                    except Exception as e:
                        log.warning(f"winner send {ev['chat_id']}: {e}")
                    db.deactivate_event(ev["chat_id"], event_id=ev["id"])
        except Exception as e:
            log.exception(f"timer_loop: {e}")


async def health_handler(request: web.Request):
    return web.Response(text="OK")


@dp.callback_query.outer_middleware()
async def _log_callback(handler, event, data):
    try:
        chat_id = event.message.chat.id if event.message else None
        log.info(f"callback in: data={event.data!r} user={event.from_user.id} chat={chat_id}")
    except Exception:
        pass
    return await handler(event, data)


@dp.message.outer_middleware()
async def _log_message(handler, event, data):
    """Фиксируем тип и состояние входящего сообщения (без текста)."""
    try:
        text = event.text or event.caption or ""
        log.info(
            f"message in: chat={event.chat.id} type={event.content_type} "
            f"len={len(text)} state={data.get('raw_state')}"
        )
    except Exception:
        pass
    return await handler(event, data)


async def start_health_server(webhook_path: str = ""):
    port = int(os.getenv("PORT", "8080"))
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    if webhook_path:
        import json as _json
        from collections import OrderedDict

        pending_updates = set()
        done_updates: "OrderedDict[int, bool]" = OrderedDict()
        order_lock = asyncio.Lock()

        async def webhook_handler(request: web.Request):
            """Ack instantly (StaticGram retries slow webhooks), process in order."""
            if request.method != "POST":
                return web.json_response({})
            body = await request.read()
            try:
                data = _json.loads(body)
            except Exception:
                log.warning("webhook: bad json body")
                return web.json_response({})
            uid = data.get("update_id")
            if isinstance(uid, int) and (uid in pending_updates or uid in done_updates):
                log.info(f"webhook duplicate ignored: update_id={uid}")
                return web.json_response({})
            if isinstance(uid, int):
                pending_updates.add(uid)
            kind = next(iter(set(data) - {"update_id"}), "?")
            cbdata = (data.get("callback_query") or {}).get("data")
            details = ""
            if kind == "message":
                m = data.get("message") or {}
                ch = m.get("chat") or {}
                frm = m.get("from") or {}
                details = (
                    f" chat_type={ch.get('type')} chat_id={ch.get('id')}"
                    f" from={frm.get('id')} text={str(m.get('text'))[:90]!r}"
                )
            elif kind == "callback_query":
                m = (data.get("callback_query") or {}).get("message") or {}
                details = f" msg_id={m.get('message_id')} msg_text={str(m.get('text'))[:60]!r}"
            log.info(f"webhook in: update_id={uid} kind={kind} data={cbdata!r}{details}")
            WEBHOOK_INFLIGHT["n"] += 1
            asyncio.create_task(sprite_task_put())

            async def _process():
                ok = False
                try:
                    async with order_lock:
                        await dp.feed_raw_update(bot=bot, update=data)
                    ok = True
                    log.info(f"webhook processed: update_id={uid}")
                except Exception:
                    log.exception(f"webhook failed update_id={uid}")
                finally:
                    if isinstance(uid, int):
                        pending_updates.discard(uid)
                        if ok:
                            done_updates[uid] = True
                            while len(done_updates) > 2000:
                                done_updates.popitem(last=False)
                    WEBHOOK_INFLIGHT["n"] -= 1

            asyncio.create_task(_process())
            return web.json_response({})

        app.router.add_post(webhook_path, webhook_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    import aiogram as _aiogram
    log.info(f"Health server started on port {port} aiogram={_aiogram.__version__}")
    return runner


@dp.error()
async def handle_error(event: ErrorEvent):
    """После простоя Telegram отдаёт пачку updates подряд — не теряем ответы из-за flood control."""
    exc = event.exception
    if isinstance(exc, TelegramRetryAfter):
        wait = max(int(exc.retry_after), 1)
        log.warning("Лимит Telegram: жду %ss и повторяю %s", wait, type(exc.method).__name__)
        await asyncio.sleep(wait)
        try:
            await bot(exc.method)
            log.info("Повтор после лимита Telegram успешен")
        except Exception:
            log.exception("Повтор после лимита Telegram не удался")
        return True

    log.exception("Ошибка при обработке update: %s", exc)
    return True


WEBHOOK_INFLIGHT = {"n": 0}


async def sprite_task_put():
    """Refresh the Sprite keep-alive task (Tasks API over the local unix socket)."""
    sock = "/.sprite/api.sock"
    if not os.path.exists(sock):
        return
    import aiohttp
    try:
        connector = aiohttp.UnixConnector(path=sock)
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.put("http://sprite/v1/tasks/bot", json={"expire": "5m"}) as resp:
                await resp.read()
    except Exception as e:
        log.warning(f"sprite_hold put: {e}")


async def sprite_task_delete():
    sock = "/.sprite/api.sock"
    if not os.path.exists(sock):
        return
    import aiohttp
    try:
        connector = aiohttp.UnixConnector(path=sock)
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.delete("http://sprite/v1/tasks/bot") as resp:
                await resp.read()
    except Exception as e:
        log.warning(f"sprite_hold delete: {e}")


async def sprite_hold_loop():
    """Keep the Sprite awake while events need the timer loop or updates are being handled."""
    if not os.path.exists("/.sprite/api.sock"):
        return
    log.info("sprite_hold: active")
    held = False
    while True:
        try:
            needed = WEBHOOK_INFLIGHT["n"] > 0 or db.has_live_events()
        except Exception as e:
            log.warning(f"sprite_hold db: {e}")
            needed = held
        try:
            if needed:
                await sprite_task_put()
                if not held:
                    log.info("sprite_hold: acquired (events or updates pending)")
                held = True
            elif held:
                await sprite_task_delete()
                held = False
                log.info("sprite_hold: released (idle)")
        except Exception as e:
            log.warning(f"sprite_hold: {e}")
        await asyncio.sleep(10)


@dp.callback_query()
async def _unmatched_callback(cb: types.CallbackQuery):
    log.warning(f"callback unmatched: data={cb.data!r} user={cb.from_user.id}")
    await safe_answer(cb, "Кнопка устарела — откройте меню заново", show_alert=True)


async def main():
    db.init_db()
    db.ensure_owner_subscription(config.OWNER_ID)
    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    webhook_path = os.getenv("WEBHOOK_PATH", "/webhook").strip()
    if webhook_path and not webhook_path.startswith("/"):
        webhook_path = "/" + webhook_path
    if not webhook_url:
        webhook_path = ""
    health_runner = await start_health_server(webhook_path)
    asyncio.create_task(timer_loop())
    asyncio.create_task(sprite_hold_loop())

    # Ограничение времени работы для GitHub Actions: корректно останавливаем polling.
    run_seconds = int(os.getenv("BOT_RUN_SECONDS", "0") or 0)
    if run_seconds > 0:
        async def stop_after_limit():
            await asyncio.sleep(run_seconds)
            log.info(f"Время работы {run_seconds}s истекло, останавливаю polling")
            await dp.stop_polling()
        asyncio.create_task(stop_after_limit())

    log.info("Бот запущен")
    try:
        if webhook_url:
            current = ""
            try:
                info = await bot.get_webhook_info()
                current = info.url or ""
            except Exception as e:
                log.warning(f"get_webhook_info failed: {e}")
            if current == webhook_url:
                log.info("Webhook already set (secret path hidden)")
            else:
                try:
                    await bot.set_webhook(webhook_url, drop_pending_updates=False)
                    log.info("Webhook set (secret path hidden)")
                except Exception as e:
                    log.exception(f"set_webhook failed: {e}")
            log.info("Webhook mode: waiting for updates")
            await asyncio.Event().wait()
        else:
            # Polling host always wins: remove any webhook left by another host,
            # otherwise getUpdates fails with 409 Conflict.
            try:
                await bot.delete_webhook(drop_pending_updates=False)
                log.info("Webhook removed before polling")
            except Exception as e:
                log.warning(f"delete_webhook before polling failed: {e}")
            await dp.start_polling(bot)
    finally:
        await health_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())