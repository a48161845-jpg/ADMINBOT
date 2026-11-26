"""Вспомогательные функции для модулей."""

import html
import logging
import re
from typing import Optional

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message

logger = logging.getLogger(__name__)

COMMAND_PREFIXES = "/."          # команды работают и как /cur, и как .cur
_COMMAND_TEXT_RE = re.compile(r"^\s*[/.][A-Za-z]")


def escape_html(text: str) -> str:
    return html.escape(str(text), quote=False)


def text_of(message: Optional[Message]) -> str:
    """Текст сообщения или подпись к фото/файлу."""
    if message is None:
        return ""
    return message.text or message.caption or ""


def entities_of(message: Message) -> list:
    return list((message.entities if message.text else message.caption_entities) or [])


def is_command_text(text: str) -> bool:
    """«/cur 100 USD», «.cur 100 USD» — сообщение является командой."""
    return bool(_COMMAND_TEXT_RE.match(text or ""))


def get_args_raw(message: Message) -> str:
    """Всё, что идёт после команды (переводы строк сохраняются)."""
    parts = text_of(message).strip().split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def get_chat_id(message: Message) -> int:
    return message.chat.id


def _is_own(message: Message) -> bool:
    user = message.from_user
    return bool(user and user.is_bot and message.bot is not None and user.id == message.bot.id)


async def answer(target: Message, text: str):
    """Ответить в чат. Если target — сообщение самого бота, редактирует его
    (так работает «статус → результат»), иначе отправляет ответ."""

    try:
        if _is_own(target):
            return await target.edit_text(text, parse_mode=ParseMode.HTML)
        return await target.reply(text, parse_mode=ParseMode.HTML)
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return target
        logger.warning("HTML не принят Telegram (%s) — отправляю без разметки", exc)
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        if _is_own(target):
            return await target.edit_text(plain, parse_mode=None)
        return await target.reply(plain, parse_mode=None)
