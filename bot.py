"""Бот модерации и репутации для Telegram-чата (aiogram 3).

Функции:
  • репутация: /и (профиль), +реп / -реп (отзыв с фото), подробная репутация в ЛС;
  • модерация: /м (мут), /анмут, /ban,/unban,/бан,/анбан;
  • роли: /адм (1-5), /доступ;
  • удаление отзыва вместе с сообщением в чате.

Токен и уровень владельца — в конфиге ниже.
"""

import asyncio
import html
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup

# ─────────────────────────── конфиг ───────────────────────────
# Токен берём из переменной окружения (в панели AirLok: BOT_TOKEN).
# Фолбэк — только для локального запуска; в репозиторий токен не кладём.
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_OWNER_ID = int(os.getenv("BOT_OWNER_ID", "8708484648"))
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN (переменная окружения)")

STATE_FILE = Path(__file__).with_name("modbot_state.json")
EMOJI_FILE = Path(__file__).with_name("emoji_ids.json")

DEFAULT_MUTE_SEC = 24 * 3600  # если время не указано — 1 день

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ────────────────────── премиум-эмодзи ──────────────────────
# emoji_ids.json: {"🛡": "5368...", ...} (создаётся скриптом parse_emoji_pack.py)
EMOJI_IDS: dict[str, str] = {}
if EMOJI_FILE.exists():
    try:
        raw = json.loads(EMOJI_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            EMOJI_IDS = {str(r["emoji"]): str(r["id"]) for r in raw}
        elif isinstance(raw, dict):
            EMOJI_IDS = {str(k): str(v) for k, v in raw.items()}
    except Exception as exc:  # noqa: BLE001
        print(f"emoji_ids.json: {exc}")


def pe(char: str) -> str:
    """Премиум-эмодзи, если id известен, иначе — обычный символ."""
    cid = EMOJI_IDS.get(char)
    if cid:
        return f'<tg-emoji emoji-id="{cid}">{char}</tg-emoji>'
    return char


async def reply_html(message: types.Message, text: str, **kwargs):
    """Ответ с HTML по умолчанию (нужно для премиум-эмодзи)."""
    kwargs.setdefault("parse_mode", "HTML")
    return await message.reply(text, **kwargs)


# ─────────────────────────── состояние ───────────────────────────
state: dict = {
    "users": {},      # uid -> {username, name}
    "admins": {},     # chat -> {uid: level}
    "reps": [],       # список отзывов
    "mutes": {},      # chat -> {uid: {until, reason, mod, msg_id}}
    "bans": {},       # chat -> {uid: {reason, mod, msg_id}}
    "creators": [],   # "chat:uid" — владельцы чатов
    "rep_seq": 0,
}


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        for key in state:
            if key in data:
                state[key] = data[key]
    except Exception as exc:  # noqa: BLE001
        print(f"load_state: {exc}")


def _save_blocking() -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"save_state: {exc}")


_save_lock = threading.Lock()


def save_state() -> None:
    def worker() -> None:
        with _save_lock:
            _save_blocking()

    threading.Thread(target=worker, daemon=True).start()


load_state()

# ─────────────────────────── уровни ───────────────────────────
# max_mute: секунды (None — без ограничения), weight — вес отзыва в репутации.
LEVELS = {
    # assign — до какого уровня может назначать сам
    1: {"name": "Помощник", "max_mute": 3600, "ban": False, "assign": 0, "weight": 1.5},
    2: {"name": "Модератор", "max_mute": 86400, "ban": True, "assign": 0, "weight": 2.0},
    3: {"name": "Ст. модератор", "max_mute": 7 * 86400, "ban": True, "assign": 2, "weight": 2.5},
    4: {"name": "Администратор", "max_mute": None, "ban": True, "assign": 3, "weight": 3.0},
    5: {"name": "Владелец", "max_mute": None, "ban": True, "assign": 5, "weight": 4.0},
}


def chat_key(chat_id: int) -> str:
    return str(chat_id)


def lvl_of(chat_id: int, uid: int) -> int:
    return int(state["admins"].get(chat_key(chat_id), {}).get(str(uid), 0))


def set_lvl(chat_id: int, uid: int, level: int) -> None:
    table = state["admins"].setdefault(chat_key(chat_id), {})
    if level <= 0:
        table.pop(str(uid), None)
    else:
        table[str(uid)] = int(level)
    save_state()


def level_weight(level: int) -> float:
    return float(LEVELS.get(level, {}).get("weight", 1.0))


async def actor_level(message: types.Message) -> int:
    """Уровень автора сообщения: владелец бота > создатель чата > назначенный."""
    uid = message.from_user.id
    if uid == BOT_OWNER_ID:
        return 5
    chat_id = message.chat.id
    key = f"{chat_id}:{uid}"
    if key not in state["creators"]:
        try:
            member = await bot.get_chat_member(chat_id, uid)
            if member.status == "creator":
                state["creators"].append(key)
                save_state()
        except Exception:  # noqa: BLE001
            pass
    level = lvl_of(chat_id, uid)
    if key in state["creators"]:
        level = max(level, 5)
    return level


# ─────────────────────────── утилиты ───────────────────────────
def remember_user(user: types.User | None) -> None:
    if user is None or user.is_bot:
        return
    state["users"][str(user.id)] = {
        "username": (user.username or "").lower(),
        "name": user.full_name,
    }


def uid_by_username(username: str) -> int | None:
    name = username.lstrip("@").lower()
    if name.isdigit():
        return int(name)
    for uid, info in state["users"].items():
        if info.get("username") == name:
            return int(uid)
    return None


def display_name(uid: int) -> str:
    """Имя для вставки в HTML — всегда экранируется (защита от инъекций)."""
    info = state["users"].get(str(uid), {})
    if info.get("username"):
        return f"@{html.escape(info['username'])}"
    return html.escape(info.get("name") or f"id {uid}")


async def resolve_target(message: types.Message, tokens: list[str]):
    """Кому адресована команда: ответ на сообщение или @username/ID.

    Возвращает (uid | None, оставшиеся токены).
    """
    if message.reply_to_message and message.reply_to_message.from_user:
        remember_user(message.reply_to_message.from_user)
        return message.reply_to_message.from_user.id, tokens
    if tokens:
        first = tokens[0]
        if first.startswith("@") or first.lstrip("-").isdigit():
            uid = uid_by_username(first)
            if uid:
                return uid, tokens[1:]
    return None, tokens


TIME_RE = re.compile(
    r"^(\d+)\s*(д|дн|дня|дней|день|дни|d|day|days|ч|час|часа|часов|h|hour|hours|"
    r"м|мин|минута|минуты|минут|m|min|mins|minute|minutes|"
    r"н|нед|неделя|недели|недель|w|week|weeks)$",
    re.IGNORECASE,
)
TIME_UNITS = {
    "д": 86400, "дн": 86400, "дня": 86400, "дней": 86400, "день": 86400, "дни": 86400,
    "d": 86400, "day": 86400, "days": 86400,
    "ч": 3600, "час": 3600, "часа": 3600, "часов": 3600, "h": 3600, "hour": 3600, "hours": 3600,
    "м": 60, "мин": 60, "минута": 60, "минуты": 60, "минут": 60, "m": 60, "min": 60, "mins": 60,
    "minute": 60, "minutes": 60,
    "н": 604800, "нед": 604800, "неделя": 604800, "недели": 604800, "недель": 604800,
    "w": 604800, "week": 604800, "weeks": 604800,
}


def parse_time(token: str) -> int | None:
    match = TIME_RE.match(token.strip())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2).lower()
    seconds = amount * TIME_UNITS[unit]
    return seconds if seconds > 0 else None


def fmt_duration(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400} дн."
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч."
    if seconds % 60 == 0:
        return f"{seconds // 60} мин."
    return f"{seconds} сек."


def command_filter(*names: str):
    pattern = r"^/(?:" + "|".join(names) + r")(?:@[A-Za-z0-9_]+)?(?:\s|$)"
    return F.text.regexp(pattern, flags=re.IGNORECASE)


async def ensure_bot_can_restrict(message: types.Message) -> bool:
    try:
        me = await bot.get_chat_member(message.chat.id, (await bot.get_me()).id)
        if getattr(me, "can_restrict_members", False):
            return True
    except Exception:  # noqa: BLE001
        pass
    await reply_html(message, 
        f"{pe('⚠️')} Мне не хватает прав: выдай боту «Блокировка участников»."
    )
    return False


async def deny(message: types.Message, text: str = "Недостаточно прав.") -> None:
    await reply_html(message, f"{pe('⚠️')} {text}")


# ─────────────────────────── репутация ───────────────────────────
def reps_for(chat_id: int, uid: int) -> list[dict]:
    return [
        r for r in state["reps"]
        if int(r["chat"]) == chat_id and int(r["target"]) == uid
    ]


def rep_stats(chat_id: int, uid: int) -> dict:
    rows = reps_for(chat_id, uid)
    positive = [r for r in rows if r["sign"] > 0]
    negative = [r for r in rows if r["sign"] < 0]
    pos_w = sum(level_weight(int(r.get("author_level", 0))) for r in positive)
    neg_w = sum(level_weight(int(r.get("author_level", 0))) for r in negative)
    admin_reviews = sum(1 for r in rows if int(r.get("author_level", 0)) >= 1)
    return {
        "rows": rows,
        "count": len(rows),
        "positive": len(positive),
        "negative": len(negative),
        "pos_w": pos_w,
        "neg_w": neg_w,
        "admin": admin_reviews,
    }


def verdict_text(stats: dict) -> str:
    if stats["count"] == 0:
        return "Отзывов нет — доверять не рекомендуется, лучше обратиться к гаранту."
    total_w = stats["pos_w"] + stats["neg_w"]
    ratio = stats["pos_w"] / total_w if total_w else 0.0
    if stats["negative"] == 0 and stats["positive"] >= 3 and ratio >= 0.9:
        return "Высокое доверие: много положительных отзывов, жалоб нет."
    if ratio >= 0.8 and stats["negative"] <= 1:
        return "Скорее надёжный: положительных отзывов заметно больше."
    if ratio >= 0.6:
        return "Смешанная репутация: есть жалобы, будьте внимательны."
    if ratio >= 0.4:
        return "Вызывает сомнения: лучше не рисковать деньгами и идти через гаранта."
    return "Низкое доверие: много отрицательных отзывов, сделки без гаранта не рекомендуются."


def rep_card(chat_id: int, uid: int, bot_username: str) -> str:
    stats = rep_stats(chat_id, uid)
    total = stats["count"] or 1
    pos_pct = stats["positive"] / total * 100 if stats["count"] else 0.0
    neg_pct = stats["negative"] / total * 100 if stats["count"] else 0.0
    lines = [
        f"{pe('ℹ️')} <b>Информация о пользователе</b>",
        "",
        f"{pe('🆔')} <b>ID:</b> {uid}",
        f"{pe('👤')} <b>Имя:</b> {display_name(uid)}",
        "",
        f"{pe('⭐')} <b>Репутация:</b> {stats['count']} отзыв(ов)",
        f"{pe('✅')} <b>Положительных:</b> {stats['positive']} ({pos_pct:.0f}%)",
        f"{pe('❌')} <b>Отрицательных:</b> {stats['negative']} ({neg_pct:.0f}%)",
        f"{pe('🛡')} <b>Отзывы модерации:</b> {stats['admin']}",
        "",
        f"{pe('📊')} <b>Вывод:</b> {verdict_text(stats)}",
    ]
    return "\n".join(lines)


def rep_detail_keyboard(chat_id: int, uid: int, bot_username: str) -> InlineKeyboardMarkup:
    url = f"https://t.me/{bot_username}?start=rep_{chat_id}_{uid}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Подробная репутация",
                url=url,
                style="primary",
            )
        ]]
    )


async def bot_username() -> str:
    me = await bot.get_me()
    return me.username


# /и
@dp.message(command_filter("и", "i"))
async def cmd_rep_view(message: types.Message):
    remember_user(message.from_user)
    tokens = (message.text or "").split()[1:]
    target, _ = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Ответь на сообщение пользователя или укажи @username: "
            "<code>/и @user</code>"
        )
        return
    username = await bot_username()
    await reply_html(message, 
        rep_card(message.chat.id, target, username),
        parse_mode="HTML",
        reply_markup=rep_detail_keyboard(message.chat.id, target, username),
    )


# +реп / -реп
PLUS_RE = re.compile(r"^[+＋]\s*(?:реп|rep)\b", re.IGNORECASE)
MINUS_RE = re.compile(r"^[-−–]\s*(?:реп|rep)\b", re.IGNORECASE)


@dp.message(F.text.regexp(PLUS_RE) | F.caption.regexp(PLUS_RE))
async def cmd_rep_plus(message: types.Message):
    await handle_rep(message, sign=1)


@dp.message(F.text.regexp(MINUS_RE) | F.caption.regexp(MINUS_RE))
async def cmd_rep_minus(message: types.Message):
    await handle_rep(message, sign=-1)


async def handle_rep(message: types.Message, sign: int) -> None:
    remember_user(message.from_user)
    text = (message.text or message.caption or "").strip()
    parts = text.split(maxsplit=1)
    rest_text = parts[1] if len(parts) > 1 else ""
    tokens = rest_text.split()
    # на случай "+ реп ..." (с пробелом после знака)
    if tokens and tokens[0].lower() in {"реп", "rep"}:
        tokens = tokens[1:]
    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user.id
        review_tokens = tokens
    elif tokens and (tokens[0].startswith("@") or tokens[0].lstrip("-").isdigit()):
        target = uid_by_username(tokens[0])
        review_tokens = tokens[1:]
        if target is None:
            await reply_html(message, 
                f"{pe('⚠️')} Не знаю такого пользователя. Ответь на его сообщение."
            )
            return
    else:
        await reply_html(message, 
            f"{pe('ℹ️')} Формат: <code>+реп @user отзыв</code> "
            "или ответом на сообщение."
        )
        return

    if target == message.from_user.id:
        await reply_html(message, f"{pe('⚠️')} Нельзя оставлять репутацию самому себе.")
        return
    if target == (await bot.get_me()).id:
        await reply_html(message, f"{pe('⚠️')} Боту репутацию не надо :)")
        return
    if not message.photo:
        await reply_html(message, 
            f"{pe('⚠️')} Без фото отзыв не принимается: прикрепи фото к сообщению "
            "с командой."
        )
        return

    review_text = " ".join(review_tokens).strip()[:500] or "Без текста"
    level = lvl_of(message.chat.id, message.from_user.id)
    state["rep_seq"] = int(state["rep_seq"]) + 1
    rep_id = state["rep_seq"]

    target_name = display_name(target)
    author_name = display_name(message.from_user.id)
    sign_icon = pe("✅") if sign > 0 else pe("❌")
    caption = (
        f"{sign_icon} <b>{'Положительный' if sign > 0 else 'Отрицательный'} отзыв</b>\n\n"
        f"{pe('👤')} <b>Кому:</b> {target_name}\n"
        f"{pe('🖊')} <b>От:</b> {author_name}\n"
        f"{pe('📝')} <b>Отзыв:</b> {html.escape(review_text)}"
    )

    photo_id = message.photo[-1].file_id
    try:
        sent = await bot.send_photo(
            message.chat.id,
            photo_id,
            caption=caption,
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        sent = await reply_html(message, caption, parse_mode="HTML")

    rep = {
        "id": rep_id,
        "chat": message.chat.id,
        "target": target,
        "author": message.from_user.id,
        "sign": sign,
        "text": review_text,
        "photo": photo_id,
        "created": int(time.time()),
        "author_level": level,
        "msg_id": sent.message_id,
        "rep_chat": message.chat.id,
        "check_text": caption,
    }
    state["reps"].append(rep)
    if len(state["reps"]) > 50000:
        del state["reps"][:1000]
    save_state()

    await reply_html(message, 
        f"{pe('✅')} Отзыв учтён: {target_name} "
        f"({'положительный' if sign > 0 else 'отрицательный'})."
    )


# ─────────────────── подробная репутация в ЛС ───────────────────
@dp.message(F.text.startswith("/start"))
async def cmd_start(message: types.Message):
    if message.chat.type != "private":
        await reply_html(message, 
            f"{pe('ℹ️')} Я работаю в чате. Команды: /и, +реп, -реп, /м, /ban."
        )
        return

    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if payload.startswith("rep_"):
        try:
            _, chat_raw, uid_raw = payload.split("_", 2)
            chat_id, uid = int(chat_raw), int(uid_raw)
        except Exception:  # noqa: BLE001
            await message.answer("Некорректная ссылка на репутацию.")
            return
        await send_rep_list(message.chat.id, chat_id, uid)
        return

    await message.answer(
        f"{pe('ℹ️')} <b>Бот модерации и репутации</b>\n\n"
        "Открой репутацию кнопкой «Подробная репутация» под карточкой в чате.",
        parse_mode="HTML",
    )


async def send_rep_list(dm_chat_id: int, chat_id: int, uid: int) -> None:
    stats = rep_stats(chat_id, uid)
    header = (
        f"{pe('⭐')} <b>Репутация {display_name(uid)}</b>\n\n"
        f"{pe('✅')} Положительных: {stats['positive']}\n"
        f"{pe('❌')} Отрицательных: {stats['negative']}\n"
        f"{pe('🛡')} Отзывов модерации: {stats['admin']}\n\n"
        f"{pe('📊')} {verdict_text(stats)}"
    )
    rows = stats["rows"][-40:]
    keyboard_rows = []
    line = []
    for rep in rows:
        icon = "✅" if rep["sign"] > 0 else "❌"
        label = f"{icon} #{rep['id']}"
        style = "success" if rep["sign"] > 0 else "danger"
        line.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"rv|{rep['id']}",
                style=style,
            )
        )
        if len(line) == 4:
            keyboard_rows.append(line)
            line = []
    if line:
        keyboard_rows.append(line)
    if not keyboard_rows:
        await bot.send_message(dm_chat_id, header + "\n\nОтзывов пока нет.", parse_mode="HTML")
        return
    await bot.send_message(
        dm_chat_id,
        header + "\n\nВыбери отзыв:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
    )


def find_rep(rep_id: int) -> dict | None:
    for rep in state["reps"]:
        if int(rep["id"]) == rep_id:
            return rep
    return None


@dp.callback_query(F.data.startswith("rv|"))
async def cb_rep_detail(callback: types.CallbackQuery):
    rep_id = int(callback.data.split("|", 1)[1])
    rep = find_rep(rep_id)
    if rep is None:
        await callback.answer("Отзыв уже удалён.", show_alert=True)
        return
    await callback.answer()

    created = datetime.fromtimestamp(int(rep["created"]), tz=timezone.utc).strftime("%d.%m.%Y %H:%M")
    sign_text = "Положительный" if rep["sign"] > 0 else "Отрицательный"
    icon = pe("✅") if rep["sign"] > 0 else pe("❌")
    level = int(rep.get("author_level", 0))
    author_tag = f" (ур. {level})" if level else ""
    caption = (
        f"{icon} <b>{sign_text} отзыв #{rep['id']}</b>\n\n"
        f"{pe('👤')} <b>От:</b> {display_name(int(rep['author']))}{author_tag}\n"
        f"{pe('📝')} <b>Текст:</b> {html.escape(str(rep['text']))}\n"
        f"{pe('🕘')} <b>Дата:</b> {created}"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Назад к списку",
                callback_data=f"rvb|{rep['chat']}|{rep['target']}",
                style="primary",
            )
        ]]
    )
    if rep.get("photo"):
        await callback.message.answer_photo(
            rep["photo"], caption=caption, parse_mode="HTML", reply_markup=markup
        )
    else:
        await callback.message.answer(caption, parse_mode="HTML", reply_markup=markup)


@dp.callback_query(F.data.startswith("rvb|"))
async def cb_rep_back(callback: types.CallbackQuery):
    _, chat_raw, uid_raw = callback.data.split("|", 2)
    await callback.answer()
    await send_rep_list(callback.message.chat.id, int(chat_raw), int(uid_raw))


# ─────────────────────────── модерация ───────────────────────────
@dp.message(command_filter("м", "m", "mute", "мут"))
async def cmd_mute(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 1:
        return await deny(message, "Нет доступа к мутам.")

    tokens = (message.text or "").split()[1:]
    target, rest = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Формат: <code>/м @user 1д причина</code> "
            "или ответом на сообщение."
        )
        return
    if target == message.from_user.id:
        return await deny(message, "Себя мутить не нужно.")
    if target == (await bot.get_me()).id:
        return await deny(message, "Бота мутить нельзя.")

    target_level = lvl_of(message.chat.id, target)
    if target_level >= level and target_level > 0:
        return await deny(message, "Нельзя мутить участника с равным или высшим доступом.")

    duration = DEFAULT_MUTE_SEC
    reason_tokens = rest
    if rest and parse_time(rest[0]):
        duration = parse_time(rest[0]) or DEFAULT_MUTE_SEC
        reason_tokens = rest[1:]

    max_mute = LEVELS.get(level, {}).get("max_mute")
    if max_mute is not None and duration > max_mute:
        return await deny(
            message,
            f"Твой уровень позволяет мут до {fmt_duration(max_mute)}.",
        )

    reason = html.escape(" ".join(reason_tokens).strip()[:200]) or "Не указана"
    if not await ensure_bot_can_restrict(message):
        return

    until = datetime.now(timezone.utc) + timedelta(seconds=duration)
    try:
        await bot.restrict_chat_member(
            message.chat.id,
            target,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until,
        )
    except TelegramBadRequest as exc:
        await reply_html(message, f"{pe('⚠️')} Не удалось замутить: {exc.message}")
        return

    mod = display_name(message.from_user.id)
    text = (
        f"{pe('🔇')} <b>Участник в муте</b>\n\n"
        f"{pe('👤')} <b>Кто:</b> {display_name(target)}\n"
        f"{pe('⏳')} <b>Срок:</b> {fmt_duration(duration)}\n"
        f"{pe('📝')} <b>Причина:</b> {reason}\n"
        f"{pe('🛡')} <b>Модератор:</b> {mod}"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Размутить",
                callback_data=f"unm|{message.chat.id}|{target}",
                style="success",
            )
        ]]
    )
    sent = await reply_html(message, text, parse_mode="HTML", reply_markup=markup)
    state["mutes"].setdefault(chat_key(message.chat.id), {})[str(target)] = {
        "until": int(until.timestamp()),
        "reason": reason,
        "mod": message.from_user.id,
        "msg_id": sent.message_id,
    }
    save_state()


@dp.message(command_filter("анмут", "unmute", "размут"))
async def cmd_unmute(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 2:
        return await deny(message, "Размут доступен с уровня «Модератор» (2).")

    tokens = (message.text or "").split()[1:]
    target, rest = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Ответь на сообщение или укажи @username: <code>/анмут @user причина</code>"
        )
        return

    try:
        await bot.restrict_chat_member(
            message.chat.id,
            target,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
    except TelegramBadRequest as exc:
        await reply_html(message, f"{pe('⚠️')} Не удалось размутить: {exc.message}")
        return

    reason = " ".join(rest).strip()
    mute_table = state["mutes"].get(chat_key(message.chat.id), {})
    entry = mute_table.pop(str(target), None)
    save_state()

    if entry and entry.get("msg_id"):
        try:
            original = (
                f"{pe('🔇')} <b>Участник в муте</b>\n\n"
                f"{pe('👤')} <b>Кто:</b> {display_name(target)}\n"
                f"{pe('⏳')} <b>Срок:</b> был снят досрочно\n"
                f"{pe('📝')} <b>Причина:</b> {entry.get('reason', '—')}\n"
                f"{pe('🛡')} <b>Модератор:</b> {display_name(int(entry.get('mod', 0)))}"
            )
            suffix = f"\n\n{pe('✅')} <b>Размучен:</b> {display_name(message.from_user.id)}"
            if reason:
                suffix += f"\n{pe('📝')} <b>Причина размута:</b> {reason}"
            await bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=int(entry["msg_id"]),
                text=original + suffix,
                parse_mode="HTML",
            )
        except Exception:  # noqa: BLE001
            pass

    await reply_html(message, f"{pe('✅')} {display_name(target)} размучен.")


@dp.message(command_filter("ban", "бан"))
async def cmd_ban(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 2 or not LEVELS.get(level, {}).get("ban"):
        return await deny(message, "Нет доступа к банам.")

    tokens = (message.text or "").split()[1:]
    target, rest = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Формат: <code>/ban @user причина</code> или ответом на сообщение."
        )
        return
    if target == message.from_user.id:
        return await deny(message, "Себя банить не надо.")
    if target == (await bot.get_me()).id:
        return await deny(message, "Бота банить нельзя.")

    target_level = lvl_of(message.chat.id, target)
    if target_level >= level and target_level > 0:
        return await deny(message, "Нельзя банить участника с равным или высшим доступом.")

    reason = html.escape(" ".join(rest).strip()[:200]) or "Не указана"
    if not await ensure_bot_can_restrict(message):
        return
    try:
        await bot.ban_chat_member(message.chat.id, target)
    except TelegramBadRequest as exc:
        await reply_html(message, f"{pe('⚠️')} Не удалось забанить: {exc.message}")
        return

    text = (
        f"{pe('🚫')} <b>Участник в бане</b>\n\n"
        f"{pe('👤')} <b>Кто:</b> {display_name(target)}\n"
        f"{pe('⏳')} <b>Срок:</b> бессрочно\n"
        f"{pe('📝')} <b>Причина:</b> {reason}\n"
        f"{pe('🛡')} <b>Модератор:</b> {display_name(message.from_user.id)}"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Разбанить",
                callback_data=f"unban|{message.chat.id}|{target}",
                style="success",
            )
        ]]
    )
    sent = await reply_html(message, text, parse_mode="HTML", reply_markup=markup)
    state["bans"].setdefault(chat_key(message.chat.id), {})[str(target)] = {
        "reason": reason,
        "mod": message.from_user.id,
        "msg_id": sent.message_id,
    }
    save_state()


async def do_unban(chat_id: int, target: int, actor_uid: int, reason: str = "") -> tuple[bool, str]:
    try:
        await bot.unban_chat_member(chat_id, target)
    except TelegramBadRequest as exc:
        return False, exc.message
    entry = state["bans"].get(chat_key(chat_id), {}).pop(str(target), None)
    save_state()
    if entry and entry.get("msg_id"):
        try:
            text = (
                f"{pe('🚫')} <b>Участник в бане</b>\n\n"
                f"{pe('👤')} <b>Кто:</b> {display_name(target)}\n"
                f"{pe('⏳')} <b>Срок:</b> был снят\n"
                f"{pe('📝')} <b>Причина:</b> {entry.get('reason', '—')}\n"
                f"{pe('🛡')} <b>Модератор:</b> {display_name(int(entry.get('mod', 0)))}"
            )
            suffix = f"\n\n{pe('✅')} <b>Разбанен:</b> {display_name(actor_uid)}"
            if reason:
                suffix += f"\n{pe('📝')} <b>Причина:</b> {reason}"
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(entry["msg_id"]),
                text=text + suffix,
                parse_mode="HTML",
            )
        except Exception:  # noqa: BLE001
            pass
    return True, ""


@dp.message(command_filter("unban", "анбан", "разбан"))
async def cmd_unban(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 2:
        return await deny(message, "Нет доступа к разбану.")

    tokens = (message.text or "").split()[1:]
    target, rest = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Ответь на сообщение или укажи @username: <code>/unban @user причина</code>"
        )
        return

    reason = html.escape(" ".join(rest).strip()[:200])
    ok, error = await do_unban(message.chat.id, target, message.from_user.id, reason)
    if not ok:
        await reply_html(message, f"{pe('⚠️')} Не удалось разбанить: {error}")
        return
    await reply_html(message, f"{pe('✅')} {display_name(target)} разбанен.")


@dp.callback_query(F.data.startswith("unm|"))
async def cb_unmute(callback: types.CallbackQuery):
    _, chat_raw, uid_raw = callback.data.split("|", 2)
    chat_id, target = int(chat_raw), int(uid_raw)
    level = lvl_of(chat_id, callback.from_user.id)
    if callback.from_user.id == BOT_OWNER_ID:
        level = 5
    if level < 2:
        await callback.answer("Размут доступен с уровня 2.", show_alert=True)
        return
    try:
        await bot.restrict_chat_member(
            chat_id,
            target,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
    except TelegramBadRequest as exc:
        await callback.answer(f"Ошибка: {exc.message}", show_alert=True)
        return
    state["mutes"].get(chat_key(chat_id), {}).pop(str(target), None)
    save_state()
    await callback.answer("Размучен")
    try:
        await callback.message.edit_text(
            callback.message.html_text
            + f"\n\n{pe('✅')} <b>Размучен:</b> {display_name(callback.from_user.id)}",
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:  # noqa: BLE001
        pass


@dp.callback_query(F.data.startswith("unban|"))
async def cb_unban(callback: types.CallbackQuery):
    _, chat_raw, uid_raw = callback.data.split("|", 2)
    chat_id, target = int(chat_raw), int(uid_raw)
    level = lvl_of(chat_id, callback.from_user.id)
    if callback.from_user.id == BOT_OWNER_ID:
        level = 5
    if level < 2:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    ok, error = await do_unban(chat_id, target, callback.from_user.id)
    if not ok:
        await callback.answer(f"Ошибка: {error}", show_alert=True)
        return
    await callback.answer("Разбанен")


# ─────────────────────────── роли ───────────────────────────
@dp.message(command_filter("адм", "adm"))
async def cmd_admin_level(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 3 or LEVELS.get(level, {}).get("assign", 0) <= 0:
        return await deny(message, "Назначать доступ могут ст. модераторы и выше.")

    tokens = (message.text or "").split()[1:]
    if not tokens or not tokens[0].lstrip("+-").isdigit():
        await reply_html(message, 
            f"{pe('ℹ️')} Формат: <code>/адм 3</code> (ответом или @username). "
            "0 — снять доступ."
        )
        return
    new_level = int(tokens[0])
    if not 0 <= new_level <= 5:
        return await deny(message, "Уровень должен быть от 0 до 5.")

    target, _ = await resolve_target(message, tokens[1:])
    if target is None:
        await reply_html(message, f"{pe('ℹ️')} Укажи, кому: ответом или @username.")
        return
    if target == message.from_user.id:
        return await deny(message, "Свой уровень менять нельзя.")
    if target == BOT_OWNER_ID and level < 5:
        return await deny(message, "Владельца бота менять нельзя.")

    target_level = lvl_of(message.chat.id, target)
    if target_level >= level and target != BOT_OWNER_ID:
        return await deny(message, "Нельзя менять доступ равному или старшему.")

    max_assign = LEVELS.get(level, {}).get("assign", 0)
    if new_level > max_assign:
        return await deny(message, f"Твой уровень позволяет назначать до {max_assign}.")

    set_lvl(message.chat.id, target, new_level)
    if new_level == 0:
        await reply_html(message, f"{pe('✅')} {display_name(target)} лишён доступа.")
    else:
        await reply_html(message, 
            f"{pe('✅')} {display_name(target)} — уровень {new_level} "
            f"({LEVELS[new_level]['name']})."
        )


@dp.message(command_filter("доступ", "dostup"))
async def cmd_dostup(message: types.Message):
    remember_user(message.from_user)
    level = await actor_level(message)
    if level < 4:
        return await deny(message, "Выдавать доступ могут администраторы 4 уровня и выше.")

    tokens = (message.text or "").split()[1:]
    remove = bool(tokens and tokens[0] in {"-", "снять", "remove"})
    if remove:
        tokens = tokens[1:]
    target, _ = await resolve_target(message, tokens)
    if target is None:
        await reply_html(message, 
            f"{pe('ℹ️')} Формат: <code>/доступ @user</code> (ответом или по нику)."
        )
        return

    if remove:
        set_lvl(message.chat.id, target, 0)
        await reply_html(message, f"{pe('✅')} Доступ снят: {display_name(target)}.")
        return

    if lvl_of(message.chat.id, target) >= 2:
        await reply_html(message, f"{pe('ℹ️')} У {display_name(target)} уже есть доступ.")
        return
    set_lvl(message.chat.id, target, 2)
    await reply_html(message, 
        f"{pe('✅')} {display_name(target)} получил доступ к модерации (уровень 2)."
    )


@dp.message(command_filter("помощь", "help", "старт"))
async def cmd_help(message: types.Message):
    text = (
        f"{pe('ℹ️')} <b>Команды</b>\n\n"
        f"{pe('⭐')} <b>Репутация</b>\n"
        "<code>/и @user</code> — карточка репутации (или ответом)\n"
        "<code>+реп @user текст</code> — положительный отзыв (с фото)\n"
        "<code>-реп @user текст</code> — отрицательный отзыв (с фото)\n\n"
        f"{pe('🔇')} <b>Муты</b>\n"
        "<code>/м @user 1д причина</code> — мут (ответом можно без @user)\n\n"
        f"{pe('🚫')} <b>Баны и снятие</b>\n"
        "<code>/анмут @user [причина]</code> — снять мут (уровень 2+)\n"
        "<code>/ban @user причина</code> · <code>/unban @user</code> (уровень 2+)\n"
        "Русские: <code>/бан</code>, <code>/анбан</code>\n\n"
        f"{pe('🛡')} <b>Доступ</b>\n"
        "<code>/адм 1-5</code> — уровень (ст. модератор — 1–2, админ — 1–3, владелец — 1–5)\n"
        "<code>/доступ @user</code> — базовый доступ (уровень 2)\n\n"
        "<b>Уровни:</b> 1 — Помощник (мут), 2 — Модератор (+бан/размут), "
        "3 — Ст. модератор (+назначение 1–2), 4 — Администратор (+1–3), 5 — Владелец (всё).\n"
        "<b>Время:</b> 1д, 1ч, 1м, 1н."
    )
    await reply_html(message, text, parse_mode="HTML")


# ─────────────────── синхронизация удалённых отзывов ───────────────────
async def rep_sync_loop() -> None:
    """Удаляет отзывы, чьи сообщения в чате были удалены (проверка раз в 10 мин)."""
    while True:
        await asyncio.sleep(600)
        changed = False
        for rep in list(state["reps"]):
            msg_id = rep.get("msg_id")
            chat_id = rep.get("rep_chat") or rep.get("chat")
            if not msg_id or not chat_id:
                continue
            try:
                if rep.get("photo"):
                    await bot.edit_message_caption(
                        chat_id=int(chat_id),
                        message_id=int(msg_id),
                        caption=rep.get("check_text", " "),
                        parse_mode="HTML",
                    )
                else:
                    await bot.edit_message_text(
                        chat_id=int(chat_id),
                        message_id=int(msg_id),
                        text=rep.get("check_text", " "),
                        parse_mode="HTML",
                    )
            except TelegramBadRequest as exc:
                text = (exc.message or "").lower()
                if "not found" in text:
                    state["reps"].remove(rep)
                    changed = True
            except Exception:  # noqa: BLE001
                continue
        if changed:
            save_state()


class AntiFloodMiddleware(BaseMiddleware):
    """Не чаще одного действия в interval секунд на пользователя."""

    def __init__(self, interval: float = 1.5) -> None:
        self.interval = interval
        self.last: dict[int, float] = {}

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and not getattr(user, "is_bot", False):
            now = time.time()
            if now - self.last.get(user.id, 0) < self.interval:
                return None
            self.last[user.id] = now
            if len(self.last) > 5000:
                for uid in [k for k, v in self.last.items() if now - v > 3600]:
                    self.last.pop(uid, None)
        return await handler(event, data)


class ChatTypeMiddleware(BaseMiddleware):
    """Игнорируем каналы: там нет участников для модерации."""

    async def __call__(self, handler, event, data):
        chat = getattr(event, "chat", None)
        if chat is None:
            chat = getattr(getattr(event, "message", None), "chat", None)
        if chat is not None and getattr(chat, "type", None) == "channel":
            return None
        return await handler(event, data)


class UserCacheMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and not getattr(user, "is_bot", False):
            remember_user(user)
        return await handler(event, data)


dp.message.middleware(ChatTypeMiddleware())
dp.message.middleware(AntiFloodMiddleware(1.5))
dp.message.middleware(UserCacheMiddleware())

dp.callback_query.middleware(ChatTypeMiddleware())
dp.callback_query.middleware(AntiFloodMiddleware(0.7))
dp.callback_query.middleware(UserCacheMiddleware())


@dp.errors()
async def on_error(event: types.ErrorEvent) -> bool:
    """Глобальный перехват ошибок: бот не падает, детали — в консоль."""
    print(f"handler error: {type(event.exception).__name__}: {event.exception}")
    return True


async def main() -> None:
    asyncio.create_task(rep_sync_loop())
    print("bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
