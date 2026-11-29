# bot.py
import asyncio
import logging
import os
import time
import re
import random
import html
import datetime

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent, InlineKeyboardMarkup, LabeledPrice, PreCheckoutQuery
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
dp = Dispatcher(storage=MemoryStorage())


class EventForm(StatesGroup):
    choosing_type = State()
    choosing_time = State()
    entering_custom_time = State()
    choosing_group = State()
    entering_text = State()
    entering_chance = State()
    entering_gift_text = State()
    choosing_publish = State()
    entering_delay = State()


class AdminForm(StatesGroup):
    waiting_username_add = State()
    waiting_username_remove = State()
    waiting_days = State()
    waiting_change_target = State()
    waiting_change_days = State()
    waiting_admin_target = State()


def is_owner(user_id: int) -> bool:
    return user_id == config.OWNER_ID


def is_admin(user_id: int) -> bool:
    """Владелец или добавленный админ бота."""
    return is_owner(user_id) or db.is_admin(user_id)


def mention(user: types.User) -> str:
    if user.username:
        return f"@{user.username}"
    return f'<a href="tg://user?id={user.id}">{user.first_name}</a>'


def emoji(key: str) -> str:
    fallbacks = {
        "crown": "👑", "gem": "💎", "warn": "⚠️",
        "cross": "❌", "star": "⭐", "gear": "⚙️",
        "bell": "🔔", "question": "❓", "gift": "🎁", "admin": "🛡️",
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


def has_active_sub(user_id: int) -> bool:
    sub = db.get_subscription(user_id)
    if not sub:
        return False
    expires_at = sub[2]
    try:
        exp_date = datetime.datetime.strptime(expires_at, "%Y-%m-%d").date()
        return datetime.date.today() <= exp_date
    except:
        return False


def ever_had_sub(user_id: int) -> bool:
    sub = db.get_subscription(user_id)
    return sub is not None


def back_keyboard(callback_data: str = "back_to_main") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Назад", callback_data=callback_data, icon_custom_emoji_id="425584634348836108")
    return kb.as_markup()


def rollback_keyboard(user_id: int, expires_at: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(
        text="Откатить",
        callback_data=f"rollback_sub:{user_id}:{expires_at}",
        icon_custom_emoji_id=config.EMOJI["cross"],
    )
    return kb.as_markup()


def event_type_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Перебитие", callback_data="event_type:bump", icon_custom_emoji_id=config.EMOJI["crown"])
    kb.button(text="Подарок за актив в чате", callback_data="event_type:gift", icon_custom_emoji_id=config.EMOJI["gift"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    return kb.as_markup()


async def show_step(cb: types.CallbackQuery, text: str, markup: InlineKeyboardMarkup):
    """Показывает шаг в том же сообщении, где была нажата кнопка. Никогда не роняет хендлер."""
    try:
        await cb.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
        return
    except Exception as e:
        log.warning(f"show_step edit: {e}")
    try:
        await cb.message.answer(text, reply_markup=markup, parse_mode="HTML")
    except Exception as e:
        log.warning(f"show_step answer: {e}")


async def resolve_target(raw: str, kind: str):
    """Возвращает (user_id, username). Не пропускает несуществующие аккаунты."""
    raw = raw.strip()
    if kind == "id":
        if not re.fullmatch(r"\d{1,15}", raw) or int(raw) <= 0:
            raise ValueError("Похоже, это не ID: нужны только цифры (до 15 знаков).")
        try:
            chat = await bot.get_chat(int(raw))
        except Exception:
            raise ValueError("Пользователь с таким ID не найден.")
    else:
        uname = raw.lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", uname):
            raise ValueError("Некорректный юзернейм: 4–32 символа, латиница, цифры и _.")
        try:
            chat = await bot.get_chat(f"@{uname}")
        except Exception:
            raise ValueError("Пользователь с таким юзернеймом не найден.")
        if chat.type != "private":
            raise ValueError("Это чат или канал, а не пользователь.")

    if chat.type != "private":
        raise ValueError("Это чат или канал, а не пользователь.")
    return chat.id, chat.username or chat.first_name or raw


async def find_subscription_target(raw: str):
    """Ищет пользователя по ID/юзернейму: сначала в базе бота, потом через Telegram."""
    raw = raw.strip()
    if re.fullmatch(r"\d{1,15}", raw):
        uid = int(raw)
        sub = db.get_subscription(uid)
        if sub:
            return uid, sub[1] or str(uid), sub[2]
        for admin_id, admin_name in db.get_admins():
            if admin_id == uid:
                return uid, admin_name or str(uid), None
        for ev in db.get_all_events():
            if ev.get("leader_id") == uid and ev.get("leader_name"):
                return uid, ev["leader_name"], None
        try:
            chat = await bot.get_chat(uid)
            if chat.type == "private":
                return uid, chat.username or chat.first_name or str(uid), None
        except Exception:
            pass
        return None

    uname = raw.lstrip("@")
    for uid, uname_db, exp, status in db.get_all_subscriptions():
        if uname_db and uname_db.lower() == uname.lower():
            return uid, uname_db, exp
    for admin_id, admin_name in db.get_admins():
        if admin_name and admin_name.lower() == uname.lower():
            return admin_id, admin_name, None
    for ev in db.get_all_events():
        name = ev.get("leader_name")
        if name and name.lower() == uname.lower() and ev.get("leader_id"):
            return ev["leader_id"], name, None
    try:
        chat = await bot.get_chat(f"@{uname}")
        if chat.type == "private":
            return chat.id, chat.username or chat.first_name or uname, None
    except Exception:
        pass
    return None


def can_manage_event(user_id: int, event: dict) -> bool:
    return is_admin(user_id) or (event and event.get("creator_id") == user_id)


async def send_event_controls(user_id: int, chat_id: int, event_type: str,
                              hold_seconds: int = 0, chance: float = 0,
                              chat_title: str = None):
    """Все кнопки управления ивентом уходят в личку создателю."""
    kb = InlineKeyboardBuilder()
    kb.button(text="Статус", callback_data=f"event_status:{chat_id}", icon_custom_emoji_id="2206286357721184282")
    kb.button(text="Перезапустить", callback_data=f"event_restart:{chat_id}", icon_custom_emoji_id="298925179321283141")
    kb.button(text="Отмена", callback_data=f"event_cancel:{chat_id}", icon_custom_emoji_id="2118692959094759703")
    ev = db.get_event(chat_id)
    live = bool(ev and (ev["active"] or ev.get("publish_at")))
    # Пока ивент активен/запланирован, выйти из панели нельзя — только отмена.
    if not live:
        kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
    kb.adjust(2)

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
        f'{emoji("gear")} <b>Управление ивентом</b>\n{place}\nТип: <b>{name}</b>\n{info}\n\n'
        f"Управление только здесь, в личке бота."
        + ("\nПока ивент активен, выход отключён — сначала отмените его." if live else ""),
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


async def get_admin_groups(user_id: int):
    groups = db.get_known_groups()
    valid_groups = []
    
    if is_admin(user_id):
        return groups
        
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


@dp.callback_query(F.data.startswith("rollback_sub:"))
async def rollback_sub_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("У вас нет прав!", show_alert=True)
        return
    await cb.answer()

    parts = cb.data.split(":")
    if len(parts) != 3:
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        return
    expires_at = parts[2]

    sub = db.get_subscription(user_id)
    if not sub or sub[2] != expires_at:
        await cb.answer("Подписка уже изменена или откачена.", show_alert=True)
        return

    db.remove_subscription(user_id)
    try:
        text = (cb.message.html_text or "") + "\n\n↩️ <b>Подписка откачена.</b>"
        await cb.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
    except Exception as e:
        log.warning(f"rollback log edit: {e}")


@dp.message(F.chat.type == "private", F.text == "/admin")
async def admin_cmd(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Выдать подписку", callback_data="admin_add")
    kb.button(text="Забрать подписку", callback_data="admin_remove")
    kb.button(text="Забрать подписку у всех", callback_data="admin_remove_all")
    kb.button(text="Изменить время подписки", callback_data="admin_changesub")
    kb.button(text="Список пользователей", callback_data="admin_list")
    kb.button(text="Обновить бесплатную всем", callback_data="admin_free_all")
    if is_owner(message.from_user.id):
        kb.button(text="Добавить админа", callback_data="admin_add_admin", icon_custom_emoji_id=config.EMOJI["admin"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await message.answer("<b>Админ-панель</b>", reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "admin_panel")
async def admin_panel_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer("У вас нет прав!", show_alert=True)
        return
    await cb.answer()
    await state.clear()

    try:
        await cb.message.delete()
    except:
        pass

    kb = InlineKeyboardBuilder()
    kb.button(text="Выдать подписку", callback_data="admin_add")
    kb.button(text="Забрать подписку", callback_data="admin_remove")
    kb.button(text="Забрать подписку у всех", callback_data="admin_remove_all")
    kb.button(text="Изменить время подписки", callback_data="admin_changesub")
    kb.button(text="Список пользователей", callback_data="admin_list")
    kb.button(text="Обновить бесплатную всем", callback_data="admin_free_all")
    if is_owner(cb.from_user.id):
        kb.button(text="Добавить админа", callback_data="admin_add_admin", icon_custom_emoji_id=config.EMOJI["admin"])
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    
    await cb.message.answer("<b>Админ-панель</b>", reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "admin_add")
async def admin_add_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await cb.answer()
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
    await cb.answer()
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
    await cb.answer()
    _, kind, action = cb.data.split(":")
    await state.update_data(target_kind=kind)
    await state.set_state(AdminForm.waiting_username_add if action == "add" else AdminForm.waiting_username_remove)
    if kind == "id":
        prompt = "Введи <b>ID пользователя</b> (только цифры). Аккаунт будет проверен через Telegram."
    else:
        prompt = "Введи <b>юзернейм</b> (например, @username). Аккаунт будет проверен через Telegram."
    await show_step(cb, prompt, back_keyboard("admin_panel"))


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
        await cb.answer("Сначала укажи пользователя заново.", show_alert=True)
        return
    await cb.answer()

    new_exp = (datetime.date.today() + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    db.set_subscription(user_id, username, new_exp, "Premium")

    log_id = db.get_setting("log_chat_id")
    if log_id:
        try:
            await bot.send_message(
                int(log_id),
                f"👑 Админ выдал подписку <b>{html.escape(username)}</b> (ID: {user_id}) на {days} дней.\nДо: {new_exp}",
                parse_mode="HTML",
                reply_markup=rollback_keyboard(user_id, new_exp),
            )
        except Exception:
            pass

    await cb.message.edit_text(
        f"✅ Подписка для <b>{username}</b> (ID: <code>{user_id}</code>) выдана до {new_exp}!",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.message(AdminForm.waiting_username_remove, F.text)
async def process_remove_username(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    data = await state.get_data()
    raw = message.text.strip()
    username = raw.lstrip("@")
    user_id = None
    removed = 0

    # Сначала пробуем проверить аккаунт через Telegram.
    try:
        user_id, username = await resolve_target(raw, data.get("target_kind", "username"))
        removed = db.remove_subscription(user_id) + db.remove_subscription_by_username(username)
    except ValueError:
        pass

    # Если Telegram не нашёл аккаунт (старый ID 0, удалённый юзернейм и т.п.),
    # всё равно пробуем забрать подписку прямо из базы.
    if not removed:
        if raw.isdigit():
            removed = db.remove_subscription(int(raw))
        else:
            removed = db.remove_subscription_by_username(username)

    if not removed:
        await message.answer(
            "❌ Подписка не найдена. Проверь ID/юзернейм или воспользуйся "
            "кнопкой «Забрать подписку у всех».",
            reply_markup=back_keyboard("admin_panel"),
        )
        return

    await state.clear()
    who = html.escape(f"@{username}") if username else "пользователь"
    tail = f" (ID: <code>{user_id}</code>)" if user_id else ""
    await message.answer(
        f"✅ Подписка у <b>{who}</b>{tail} забрана.",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


@dp.callback_query(F.data == "admin_list")
async def admin_list_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id): return
    await cb.answer()
    subs = db.get_all_subscriptions()
    if not subs:
        return await cb.message.answer("Список пуст.", reply_markup=back_keyboard("admin_panel"))
    text = "📋 <b>Список подписок:</b>\n\n"
    for uid, uname, exp, status in subs:
        uname = uname or "без имени"
        safe = html.escape(uname)
        label = f"@{safe}" if re.fullmatch(r"[A-Za-z0-9_]{4,32}", uname) else safe
        text += f"{label} (ID: {uid}) — до {exp} [{status}]\n"
    await cb.message.answer(text, parse_mode="HTML", reply_markup=back_keyboard("admin_panel"))


@dp.callback_query(F.data == "admin_remove_all")
async def admin_remove_all_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await cb.answer()
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, забрать у всех", callback_data="admin_remove_all_confirm")
    kb.button(text="Назад", callback_data="admin_panel", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await show_step(cb, "⚠️ Забрать подписку <b>у всех пользователей</b>?", kb.as_markup())


@dp.callback_query(F.data == "admin_remove_all_confirm")
async def admin_remove_all_confirm_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    await cb.answer()
    await state.clear()
    count = db.remove_all_subscriptions()
    await show_step(
        cb,
        f"✅ Подписки забраны у <b>{count}</b> пользователей.",
        back_keyboard("admin_panel"),
    )


# --- ДОБАВЛЕНИЕ АДМИНА ---
@dp.callback_query(F.data == "admin_add_admin")
async def admin_add_admin_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        await cb.answer("Только владелец может добавлять админов!", show_alert=True)
        return
    await cb.answer()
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
            "❌ Пользователь не найден ни в базе бота, ни через Telegram.\n"
            "Попробуй ID или точный юзернейм/имя, которое отображалось в боте.",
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
    await cb.answer()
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
    await cb.answer()
    subs = db.get_all_subscriptions()
    new_exp = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    count = 0
    for uid, uname, exp, status in subs:
        if not has_active_sub(uid):
            db.set_subscription(uid, uname, new_exp, "Тестовая")
            count += 1
    await cb.message.answer(
        f"✅ Выдана бесплатная подписка на 1 день для {count} пользователей.",
        parse_mode="HTML", reply_markup=back_keyboard("admin_panel"),
    )


# --- МАГАЗИН ПОДПИСОК ---
@dp.callback_query(F.data == "buy_sub")
async def buy_sub_menu(cb: types.CallbackQuery):
    await cb.answer()
    
    try:
        await cb.message.delete()
    except:
        pass
        
    kb = InlineKeyboardBuilder()
    kb.button(text="7 дней — 3000 ⭐", callback_data="pay:7:3000")
    kb.button(text="14 дней — 5000 ⭐", callback_data="pay:14:5000")
    kb.button(text="30 дней — 8500 ⭐", callback_data="pay:30:8500")
    kb.button(text="60 дней — 15000 ⭐", callback_data="pay:60:15000")
    kb.button(text="90 дней — 17500 ⭐", callback_data="pay:90:17500")
    kb.button(text="180 дней — 25000 ⭐", callback_data="pay:180:25000")
    kb.button(text="Навсегда — 50000 ⭐", callback_data="pay:36500:50000")
    kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
    kb.adjust(2)
    
    text = (
        "💎 <b>Магазин подписок</b>\n\n"
        "Выбери подходящий тариф. Оплата происходит в звёздах (XTR).\n\n"
        f'{emoji("warn")} <b>Покупая подписку, вы соглашаетесь с правилами:</b> @botinfo'
    )
    await cb.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("pay:"))
async def process_payment(cb: types.CallbackQuery):
    await cb.answer()
    _, days_str, stars_str = cb.data.split(":")
    days = int(days_str)
    stars = int(stars_str)
    
    try:
        await bot.send_invoice(
            chat_id=cb.from_user.id,
            title=f"Подписка на {days} дней" if days < 36500 else "Подписка навсегда",
            description=f"Доступ к созданию ивентов в боте на {days} дней.",
            payload=f"sub_{days}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Подписка", amount=stars)],
        )
    except Exception as e:
        await cb.answer(f"Ошибка при создании счёта: {e}", show_alert=True)


@dp.pre_checkout_query()
async def process_pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    amount = message.successful_payment.total_amount
    
    if payload.startswith("sub_"):
        days = int(payload.split("_")[1])
        user_id = message.from_user.id
        username = message.from_user.username or message.from_user.first_name
        
        new_exp = (datetime.date.today() + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
        db.set_subscription(user_id, username, new_exp, "Premium")
        
        await message.answer(
            f"✅ <b>Спасибо за покупку!</b>\n"
            f"Ваша подписка активирована до <b>{new_exp}</b>.\n"
            f"Теперь вы можете создавать ивенты!",
            parse_mode="HTML"
        )
        
        log_id = db.get_setting("log_chat_id")
        if log_id:
            try:
                await bot.send_message(
                    int(log_id), 
                    f"💰 <b>Новая покупка!</b>\n"
                    f"👤 Пользователь: @{html.escape(username)} (ID: {user_id})\n"
                    f"📅 Тариф: {days} дней\n"
                    f"⭐ Сумма: {amount} XTR",
                    parse_mode="HTML",
                    reply_markup=rollback_keyboard(user_id, new_exp),
                )
            except:
                pass
        
        await start_private(message)
    else:
        await message.answer(
            f"⭐ <b>Спасибо за поддержку!</b>\n"
            f"Вы пожертвовали <b>{amount} звёзд</b>.",
            parse_mode="HTML"
        )


# --- ОСНОВНЫЕ КОМАНДЫ ---
@dp.message(F.chat.type == "private", CommandStart())
async def start_private(message: types.Message):
    user_id = message.from_user.id
    username = f"@{message.from_user.username}" if message.from_user.username else message.from_user.first_name
    
    if not is_admin(user_id) and not has_active_sub(user_id):
        kb = InlineKeyboardBuilder()
        kb.button(text="Купить подписку", callback_data="buy_sub", icon_custom_emoji_id=config.EMOJI["gem"])
        
        if not ever_had_sub(user_id):
            kb.button(text="Получить тестовую подписку", callback_data="get_test_sub", icon_custom_emoji_id=config.EMOJI["star"])
            
        kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
        kb.adjust(1)
        
        text = (
            f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет! Я бот для проведения ивентов и случайной выдачи людям подарков за активность в чате / группе.\n\n'
            "Здесь ты можешь купить подписку, следить за ивентами, создавать их и управлять. "
            "Бот может быть недоработан если случится баг или проблема напишите в поддержку ниже:\n"
            "(Скоро будет бесплатный доступ при набирании пост. спонсоров)"
        )
        await message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        return

    kb = InlineKeyboardBuilder()
    kb.button(text="Создать ивент", callback_data="create_event", icon_custom_emoji_id="2771729411409068802")
    kb.button(text="Моя подписка", callback_data="my_sub", icon_custom_emoji_id="5870555357285996974")
    kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
    
    if is_admin(user_id):
        kb.button(text="Админ-панель", callback_data="admin_panel")
    kb.adjust(1)
    
    if is_owner(user_id):
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: Бесконечно (Owner)'
    else:
        days, hours = db.get_subscription_time_left(user_id)
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: {days} дней {hours} часов'
        
    await message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "get_test_sub")
async def get_test_sub_cb(cb: types.CallbackQuery):
    user_id = cb.from_user.id
    if has_active_sub(user_id):
        await cb.answer("У вас уже есть активная подписка!", show_alert=True)
        return
    
    if ever_had_sub(user_id):
        await cb.answer("Вы уже брали подписку ранее!", show_alert=True)
        return
    
    new_exp = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    username = cb.from_user.username or cb.from_user.first_name
    db.set_subscription(user_id, username, new_exp, "Тестовая")
    
    await cb.answer("✅ Вам выдана тестовая подписка на 1 день!", show_alert=True)
    
    try:
        await cb.message.delete()
    except:
        pass
        
    kb = InlineKeyboardBuilder()
    kb.button(text="Создать ивент", callback_data="create_event", icon_custom_emoji_id="2771729411409068802")
    kb.button(text="Моя подписка", callback_data="my_sub", icon_custom_emoji_id="5870555357285996974")
    kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
    if is_admin(user_id):
        kb.button(text="Админ-панель", callback_data="admin_panel")
    kb.adjust(1)
    
    days, hours = db.get_subscription_time_left(user_id)
    text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет @{username} у тебя осталось: {days} дней {hours} часов'
    
    await cb.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "my_sub")
async def my_sub_cb(cb: types.CallbackQuery):
    user_id = cb.from_user.id
    sub = db.get_subscription(user_id)
    
    if not is_admin(user_id) and (not sub or not has_active_sub(user_id)):
        await cb.answer("У вас нет активной подписки!", show_alert=True)
        return
        
    days, hours = db.get_subscription_time_left(user_id)
    exp_date = sub[2]
    sub_type = sub[3]
    
    if is_owner(user_id):
        sub_type = "Owner"
        exp_date = "Бесконечно"
        days = "∞"
        hours = ""

    await cb.answer(
        f"💎 Ваша подписка\n"
        f"Тип подписки: {sub_type}\n"
        f"Осталось: {days} дней {hours} часов\n"
        f"Действует до: {exp_date}",
        show_alert=True
    )


@dp.callback_query(F.data == "back_to_main")
async def back_to_main_cb(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.clear()
    try:
        await cb.message.delete()
    except:
        pass
    
    user_id = cb.from_user.id
    username = f"@{cb.from_user.username}" if cb.from_user.username else cb.from_user.first_name
    
    # Принудительно показываем главное меню подписчика (без проверки на покупку)
    kb = InlineKeyboardBuilder()
    kb.button(text="Создать ивент", callback_data="create_event", icon_custom_emoji_id="2771729411409068802")
    kb.button(text="Моя подписка", callback_data="my_sub", icon_custom_emoji_id="5870555357285996974")
    kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
    
    if is_admin(user_id):
        kb.button(text="Админ-панель", callback_data="admin_panel")
    kb.adjust(1)
    
    if is_owner(user_id):
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: Бесконечно (Owner)'
    else:
        days, hours = db.get_subscription_time_left(user_id)
        text = f'<tg-emoji emoji-id="3351476618329111640">👀</tg-emoji> Привет {username} у тебя осталось: {days} дней {hours} часов'
        
    await cb.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "create_event")
async def create_event_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    await state.clear()
    await state.set_state(EventForm.choosing_type)
    await show_step(cb, f'{emoji("gear")} <b>Создание ивента</b>\n\nВыбери тип ивента:', event_type_keyboard())


@dp.callback_query(F.data == "back_to_events")
async def back_to_events_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    await state.clear()
    await show_step(cb, f'{emoji("gear")} <b>Создание ивента</b>\n\nВыбери тип ивента:', event_type_keyboard())


@dp.callback_query(F.data == "event_type:bump")
async def event_type_bump_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    await state.clear()
    await state.update_data(event_type="bump")
    await state.set_state(EventForm.choosing_time)
    await show_step(cb, f'{emoji("crown")} <b>Перебитие</b>\n\nВыбери длительность удержания:', time_keyboard())


@dp.callback_query(F.data == "event_type:gift")
async def event_type_gift_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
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
    if not is_admin(message.from_user.id) and not has_active_sub(message.from_user.id):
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
    if not is_admin(message.from_user.id) and not has_active_sub(message.from_user.id):
        return
    await state.update_data(event_text=message.text.strip())
    await state.set_state(EventForm.choosing_publish)
    kb = InlineKeyboardBuilder()
    kb.button(text="Опубликовать сейчас", callback_data="gift_publish:now", icon_custom_emoji_id=config.EMOJI["bell"])
    kb.button(text="Опубликовать позже", callback_data="gift_publish:later")
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id="425584634348836108")
    kb.adjust(1)
    await message.answer("Когда опубликовать ивент?", reply_markup=kb.as_markup())


@dp.callback_query(F.data == "gift_publish:now")
async def gift_publish_now_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    data = await state.get_data()
    await state.clear()
    db.upsert_event(
        data["chat_id"], 0, data["event_text"],
        creator_id=cb.from_user.id, event_type="gift",
        chance=data["chance"], publish_at=None,
    )
    try:
        await bot.send_message(
            data["chat_id"],
            f'{emoji("bell")} {data["event_text"]}',
            parse_mode="HTML",
        )
    except Exception as e:
        db.deactivate_event(data["chat_id"])
        await show_step(cb, f'⚠️ Не удалось опубликовать: <code>{html.escape(str(e))}</code>', back_keyboard("back_to_main"))
        return

    await send_event_controls(
        cb.from_user.id, data["chat_id"], "gift",
        chance=data["chance"], chat_title=data.get("chat_title"),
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
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    await state.set_state(EventForm.choosing_publish)
    kb = InlineKeyboardBuilder()
    for label, minutes in (("1 мин", 1), ("5 мин", 5), ("10 мин", 10), ("30 мин", 30), ("60 мин", 60)):
        kb.button(text=label, callback_data=f"gift_delay:{minutes}")
    kb.button(text="Своё (минуты)", callback_data="gift_delay:custom")
    kb.button(text="Назад", callback_data="back_to_events", icon_custom_emoji_id="425584634348836108")
    kb.adjust(3)
    await show_step(cb, "Через сколько минут опубликовать ивент?", kb.as_markup())


@dp.callback_query(F.data.startswith("gift_delay:"))
async def gift_delay_cb(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id) and not has_active_sub(cb.from_user.id):
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    await cb.answer()
    value = cb.data.split(":", 1)[1]
    if value == "custom":
        await state.set_state(EventForm.entering_delay)
        await show_step(cb, "Введи число минут до публикации (целое число, больше 0):", back_keyboard("back_to_events"))
        return
    await _schedule_gift(cb, state, int(value))


@dp.message(EventForm.entering_delay, F.text)
async def process_delay(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id) and not has_active_sub(message.from_user.id):
        return
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("Нужно целое число минут больше 0:", reply_markup=back_keyboard("back_to_events"))
        return
    await _schedule_gift(message, state, int(raw))


async def _schedule_gift(source, state: FSMContext, minutes: int):
    data = await state.get_data()
    await state.clear()
    publish_at = time.time() + minutes * 60
    db.upsert_event(
        data["chat_id"], 0, data["event_text"],
        creator_id=source.from_user.id, event_type="gift",
        chance=data["chance"], publish_at=publish_at,
    )
    await send_event_controls(
        source.from_user.id, data["chat_id"], "gift",
        chance=data["chance"], chat_title=data.get("chat_title"),
    )
    when = (datetime.datetime.now() + datetime.timedelta(minutes=minutes)).strftime("%H:%M")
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
        await cb.answer("У вас нет подписки!", show_alert=True)
        return
    # Отвечаем на нажатие сразу, иначе StaticGram/Telegram «залипает» кнопка.
    await cb.answer()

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
    if not is_admin(message.from_user.id) and not has_active_sub(message.from_user.id):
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
    
    if not is_admin(cb.from_user.id):
        try:
            member = await bot.get_chat_member(chat_id, cb.from_user.id)
            if member.status not in ("administrator", "creator"):
                await cb.answer("❌ Вы не являетесь администратором этой группы!", show_alert=True)
                return
        except Exception as e:
            await cb.answer(f"❌ Ошибка проверки прав: {e}", show_alert=True)
            return
    await cb.answer()

    try:
        chat = await bot.get_chat(chat_id)
        chat_title = chat.title or str(chat_id)
    except:
        chat_title = str(chat_id)
        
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
    if not is_admin(message.from_user.id) and not has_active_sub(message.from_user.id):
        return
    data = await state.get_data()
    text = message.text.strip()
    await state.clear()

    chat_id = data["chat_id"]
    db.upsert_event(
        chat_id, data["hold_seconds"], text,
        creator_id=message.from_user.id, event_type="bump",
    )

    try:
        await bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception as e:
        db.deactivate_event(chat_id)
        await message.answer(f"⚠️ Не удалось опубликовать ивент: <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        return

    # Кнопки управления — только в личке создателя, в группе их нет.
    await send_event_controls(
        message.from_user.id, chat_id, "bump",
        hold_seconds=data["hold_seconds"], chat_title=data.get("chat_title"),
    )
    await message.answer(
        f'✅ Ивент «Перебитие» запущен в <b>{data.get("chat_title", chat_id)}</b>\n'
        f"Длительность: <b>{fmt_seconds(data['hold_seconds'])}</b>\n"
        f"Управление — в личке бота.",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "noop")
async def noop_cb(cb: types.CallbackQuery):
    await cb.answer("Сначала добавь бота в группу (и дай ему админку)!", show_alert=True)


# --- УПРАВЛЕНИЕ ИВЕНТОМ (ТОЛЬКО В ЛИЧКЕ БОТА) ---
@dp.callback_query(F.data.startswith("event_cancel:"))
async def event_cancel_cb(cb: types.CallbackQuery):
    chat_id = int(cb.data.split(":")[1])
    event = db.get_event(chat_id)
    if not can_manage_event(cb.from_user.id, event):
        await cb.answer("У вас нет прав!", show_alert=True)
        return
    await cb.answer()
    db.deactivate_event(chat_id)
    await cb.message.edit_text(
        "🛑 <b>Ивент отменён.</b>\n\nЧтобы запустить новый, нажми «Назад».",
        reply_markup=back_keyboard("back_to_main"), parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("event_restart:"))
async def event_restart_cb(cb: types.CallbackQuery):
    chat_id = int(cb.data.split(":")[1])
    event = db.get_event(chat_id)
    if not can_manage_event(cb.from_user.id, event):
        await cb.answer("У вас нет прав!", show_alert=True)
        return
    if not event:
        await cb.answer("Ивент не найден.", show_alert=True)
        return
    await cb.answer()

    db.upsert_event(
        chat_id, event["hold_seconds"], event["event_text"],
        creator_id=event.get("creator_id") or cb.from_user.id,
        event_type=event["event_type"], chance=event["chance"],
    )
    prefix = emoji("bell") if event["event_type"] == "gift" else ""
    try:
        await bot.send_message(chat_id, f"{prefix} {event['event_text']}".strip(), parse_mode="HTML")
    except Exception as e:
        db.deactivate_event(chat_id)
        await cb.answer(f"Не удалось перезапустить: {e}", show_alert=True)
        return

    await send_event_controls(
        cb.from_user.id, chat_id, event["event_type"],
        hold_seconds=event["hold_seconds"], chance=event["chance"],
    )
    await cb.message.edit_text(
        f"📢 <b>Ивент перезапущен!</b>\nПанель управления отправлена в личку.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[]), parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("event_status:"))
async def event_status_cb(cb: types.CallbackQuery):
    chat_id = int(cb.data.split(":")[1])
    event = db.get_event(chat_id)
    if not can_manage_event(cb.from_user.id, event):
        await cb.answer("У вас нет прав!", show_alert=True)
        return
    await cb.answer()

    if not event or not event["active"]:
        if event and event.get("publish_at"):
            when = datetime.datetime.fromtimestamp(event["publish_at"]).strftime("%H:%M")
            text = f'⏳ <b>Статус:</b> ивент запланирован на <b>{when}</b>.'
        else:
            text = "🛑 <b>Статус:</b> ивент неактивен."
    elif event["event_type"] == "gift":
        text = (
            f"✅ <b>Статус:</b> активен\n"
            f"🎁 Шанс приза: <b>{event['chance']:g}%</b>\n"
            f"Выдач подарков: <b>{len(event['notified'])}</b>\n"
            f"Работает до отмены."
        )
    elif event["leader_id"]:
        left = max(0, int(event["deadline"] - time.time()))
        time_str = f"{left // 60} мин {left % 60} сек" if left >= 60 else f"{left} сек"
        text = (
            f"✅ <b>Статус:</b> активен\n"
            f"⏳ Осталось: <b>{time_str}</b>\n"
            f"👑 Лидер: {event['leader_name']}"
        )
    else:
        text = "✅ <b>Статус:</b> активен (ожидание первого сообщения)"

    live = bool(event and (event["active"] or event.get("publish_at")))
    markup = InlineKeyboardMarkup(inline_keyboard=[]) if live else back_keyboard("back_to_main")
    await cb.message.edit_text(text, reply_markup=markup, parse_mode="HTML")


# --- ЛОГИКА ПЕРЕБИВА В ГРУППЕ ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: types.Message):
    if message.from_user is None or message.from_user.is_bot:
        return
    if message.new_chat_members or message.left_chat_member:
        return
    if not message.text and not message.photo and not message.video and not message.sticker and not message.document and not message.voice and not message.video_note:
        return
    if message.text:
        system_words = ["вступил", "вступила", "присоединился", "присоединилась", "вошел", "вошла", "приглашению", "добавил", "добавила"]
        text_lower = message.text.lower()
        if any(word in text_lower for word in system_words):
            return

    event = db.get_event(message.chat.id)
    if not event or not event["active"]:
        return

    user = message.from_user
    name = mention(user)

    if event["event_type"] == "gift":
        # Ивент работает до ручной отмены: шанс проверяется при каждом сообщении.
        # Повторные победы разрешены — розыгрыш не останавливается после выдачи.
        if random.random() * 100 < float(event["chance"] or 0):
            db.record_gift_win(message.chat.id, user.id)
            await message.answer(
                f'{emoji("gift")} <b>{name}</b> получил(а) подарок за актив в чате!',
                parse_mode="HTML",
            )
            try:
                await bot.send_message(
                    user.id,
                    f'{emoji("gift")} Поздравляем! Вы получили подарок за актив в чате.',
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    leader_id = event["leader_id"]
    if leader_id is not None and user.id == leader_id:
        return

    if not has_active_sub(user.id) and not is_admin(user.id):
        return

    deadline = time.time() + event["hold_seconds"]
    db.set_leader(message.chat.id, user.id, name, deadline)

    await message.answer(
        f"{emoji('crown')} Теперь лидерство у {name}!\n"
        f"Держись {fmt_seconds(event['hold_seconds'])}.",
        parse_mode="HTML",
    )

    # Кнопки — только в личке, в группе никаких панелей управления.
    try:
        kb = InlineKeyboardBuilder()
        kb.button(text="⏱ Узнать время", callback_data=f"checktime:{message.chat.id}")
        kb.button(text="Назад", callback_data="back_to_main", icon_custom_emoji_id="425584634348836108")
        await bot.send_message(
            user.id,
            f'{emoji("crown")} Ты лидер ивента!\nДержись {fmt_seconds(event["hold_seconds"])}.',
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
    except Exception:
        pass


# --- ОБРАБОТКА КНОПКИ ВРЕМЕНИ ---
@dp.callback_query(F.data.startswith("checktime:"))
async def check_time_callback(cb: types.CallbackQuery):
    chat_id = int(cb.data.split(":")[1])
    event = db.get_event(chat_id)
    
    if not event or not event["active"] or not event["deadline"] or not event["leader_id"]:
        await cb.answer("Ивент завершен или лидер еще не определен.", show_alert=True)
        return
        
    left = max(0, int(event["deadline"] - time.time()))
    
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
            
    await cb.answer(f"⏳ Осталось {time_str}\n👑 Лидирует: {leader_name}", show_alert=True)


# --- НАПОМИНАНИЯ О КОНЦЕ ПОДПИСКИ ---
async def check_subscription_notifications():
    """Раз в цикл проверяем подписки: за 3 дня, за 1 день и после окончания."""
    today = datetime.date.today()
    kb = InlineKeyboardBuilder()
    kb.button(text="Купить подписку", callback_data="buy_sub", icon_custom_emoji_id=config.EMOJI["gem"])
    kb.button(text="Поддержка", url="https://staticgram.top/blick/", icon_custom_emoji_id="164026562593824888")
    kb.adjust(1)
    markup = kb.as_markup()

    for user_id, username, expires_at, status in db.get_all_subscriptions():
        if is_owner(user_id):
            continue
        try:
            exp_date = datetime.datetime.strptime(expires_at, "%Y-%m-%d").date()
        except Exception:
            continue

        days_left = (exp_date - today).days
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

        try:
            await bot.send_sticker(user_id, sticker=config.SUB_EXPIRY_STICKER)
        except Exception as e:
            log.warning(f"sub expiry sticker {user_id}: {e}")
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
                try:
                    await bot.send_message(
                        ev["chat_id"],
                        f'{emoji("bell")} {ev["event_text"]}',
                        parse_mode="HTML",
                    )
                except Exception as e:
                    log.warning(f"scheduled publish {ev['chat_id']}: {e}")
                db.publish_event(ev["chat_id"])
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
                if ev["leader_id"] is None or ev["deadline"] is None:
                    continue
                left = ev["deadline"] - now
                notified = set(ev["notified"])
                creator_id = ev.get("creator_id") or config.OWNER_ID

                for t in config.THRESHOLDS:
                    if t < ev["hold_seconds"] and 0 < left <= t and t not in notified:
                        db.mark_notified(ev["chat_id"], t)
                        icon = emoji("warn") if t >= 30 else emoji("gem")
                        time_text = f"{t // 60} мин" if t % 60 == 0 else f"{t} сек"
                        # Статусы уходят создателю в личку, а не в группу.
                        try:
                            await bot.send_message(
                                creator_id,
                                f"{icon} Ивент в группе <code>{ev['chat_id']}</code>: "
                                f"осталось <b>{time_text}</b>, лидирует {ev['leader_name']}",
                                parse_mode="HTML",
                            )
                        except Exception as e:
                            log.warning(f"threshold send {ev['chat_id']}: {e}")

                if left <= 0:
                    try:
                        await bot.send_message(
                            ev["chat_id"],
                            f"{emoji('star')} <b>{ev['leader_name']}</b> продержался "
                            f"{fmt_seconds(ev['hold_seconds'])}! NFT твой! "
                            f"{emoji('gem')}\n\n"
                            f"{emoji('cross')} Ивент завершён.",
                            parse_mode="HTML",
                        )
                    except Exception as e:
                        log.warning(f"winner send {ev['chat_id']}: {e}")
                    try:
                        await bot.send_message(
                            creator_id,
                            f'{emoji("star")} Ивент в группе <code>{ev["chat_id"]}</code> завершён. '
                            f"Победитель: {ev['leader_name']}",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
                    db.deactivate_event(ev["chat_id"])
        except Exception as e:
            log.exception(f"timer_loop: {e}")


async def health_handler(request: web.Request):
    return web.Response(text="OK")


async def start_health_server():
    """Мини-сервер для Render/UptimeRobot: хост видит, что процесс жив."""
    port = int(os.getenv("PORT", "8080"))
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Health-сервер запущен на порту {port}")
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


async def main():
    db.init_db()
    health_runner = await start_health_server()
    asyncio.create_task(timer_loop())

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
        await dp.start_polling(bot)
    finally:
        await health_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())