# -*- coding: utf-8 -*-
"""
Broadcast — рассылка в личку всем, кто пользовался ботом, и во все группы/каналы,
где бот состоит.

  /broadcast <текст>     — текст читается вместе с форматированием (жирный, курсив, цитата,
                           спойлер, ссылки, премиум-эмодзи): внутри он превращается в HTML,
                           а не в «звёздочки».
  /broadcast (ответом на сообщение) — сообщение копируется как есть: с фото, видео, файлами
                           и любым оформлением.

Перед отправкой бот показывает превью и спрашивает: всем / только в личку / только в чаты /
только мне / отмена. Доступно админам бота (/рассылка — то же самое).

Список групп и каналов бот собирает сам: он запоминает каждый чат, где получил сообщение,
и ловит «бота добавили в группу» (my_chat_member). Группы доступа из /cfg тоже попадают
в список. Если бот давно сидит в группе и там ничего не писал — напиши там любую команду,
и чат появится в рассылке.

Важно: Telegram разрешает ботам отправлять кастомные (премиум) эмодзи только если у бота
куплен дополнительный username на Fragment. Иначе вместо них придёт обычный эмодзи.
"""

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.text_decorations import html_decoration

from core import ConfigValue, Module, ModuleConfig, callback, command, utils, validators

logger = logging.getLogger(__name__)

PFX = "bc"


def _kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def _b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


class BroadcastMod(Module):
    """📣 Рассылка с сохранением форматирования и премиум-эмодзи"""

    name = "Broadcast"

    def __init__(self):
        self.config = ModuleConfig(
            ConfigValue(
                "delay",
                0.05,
                "⏱ Пауза между сообщениями, секунды (Telegram: не чаще ~30 сообщений в секунду).",
                validator=validators.Float(minimum=0.03, maximum=5),
            ),
        )
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._running = False

    # ------------------------------------------------------------ получатели
    def _users(self) -> List[int]:
        """Кто писал боту в личку и ещё не заблокировал его."""
        users = self.botcfg.users()
        return [int(uid) for uid, u in users.items() if u.get("pm") and not u.get("blocked")]

    def _chats(self) -> List[int]:
        """Все группы и каналы, где бот что-то получал (реестр BotConfig)."""
        return [int(cid) for cid in self.botcfg.chats()]

    def _targets(self, mode: str) -> List[int]:
        users, chats = self._users(), self._chats()
        if mode == "users":
            return users
        if mode == "chats":
            return chats
        if mode == "me":
            return []
        return users + chats

    @staticmethod
    def _html_after_command(message) -> str:
        """Текст сообщения без команды, с форматированием в виде HTML (entities → теги)."""
        text = message.text or ""
        try:
            html = html_decoration.unparse(text, message.entities or [])
        except Exception:
            logger.exception("unparse не удался")
            html = utils.escape_html(text)
        return re.sub(r"^\s*[/.]\S+[ \t]*\n?", "", html, count=1).strip()

    # ------------------------------------------------------------ команда
    @command(
        "broadcast", aliases=("рассылка",), access="owner",
        doc="/broadcast <текст> или ответом на сообщение — рассылка в личку и во все группы",
    )
    async def broadcastcmd(self, message):
        reply = message.reply_to_message
        uid = message.from_user.id

        if reply is not None:
            payload = {"kind": "copy", "chat": reply.chat.id, "mid": reply.message_id}
            try:
                await self.bot.copy_message(message.chat.id, reply.chat.id, reply.message_id)
            except TelegramBadRequest as exc:
                await utils.answer(message, f"❌ Не получилось скопировать сообщение: {utils.escape_html(exc)}")
                return
        else:
            html = self._html_after_command(message)
            if not html:
                await utils.answer(
                    message,
                    "📣 <b>Рассылка</b>\n\n"
                    "<code>/broadcast текст</code> — разошлю текст с форматированием и премиум-эмодзи.\n"
                    "Или ответь командой <code>/broadcast</code> на готовое сообщение (с фото/видео и т.д.) — "
                    "скопирую его как есть.",
                )
                return
            payload = {"kind": "html", "html": html}
            try:
                await message.answer(html)
            except TelegramBadRequest as exc:
                await utils.answer(message, f"❌ Telegram не принял разметку: {utils.escape_html(exc)}")
                return

        self._pending[uid] = payload
        users, chats = len(self._users()), len(self._chats())
        total = users + chats
        hint = "" if chats else "\n<i>Групп пока нет: бот запомнит их, как только его добавят в группу.</i>"
        await message.answer(
            f"👆 Так будет выглядеть рассылка.\n"
            f"Получателей: <b>{total}</b> — личка {users}, группы/каналы {chats}.{hint}\n"
            f"Отправить?",
            reply_markup=_kb(
                [_b(f"✅ Всем ({total})", f"{PFX}:all"),
                 _b(f"👥 В личку ({users})", f"{PFX}:users")],
                [_b(f"💬 В чаты ({chats})", f"{PFX}:chats"),
                 _b("🧪 Только мне", f"{PFX}:me")],
                [_b("❌ Отмена", f"{PFX}:no")],
            ),
        )

    # ------------------------------------------------------------ кнопки
    @callback(PFX, access="owner")
    async def on_button(self, call: CallbackQuery):
        uid = call.from_user.id
        action = call.data.split(":")[1]

        if action == "no":
            self._pending.pop(uid, None)
            await call.message.edit_text("❌ Рассылка отменена.")
            await call.answer()
            return

        payload = self._pending.get(uid)
        if payload is None:
            await call.answer("Рассылка устарела — запусти /broadcast заново", show_alert=True)
            return
        if self._running:
            await call.answer("Уже идёт другая рассылка", show_alert=True)
            return

        self._pending.pop(uid, None)
        targets = [uid] if action == "me" else self._targets(action)
        if not targets:
            await call.answer("Некому отправлять: список пуст", show_alert=True)
            await call.message.edit_text("🫥 Получателей нет — рассылать некому.")
            return
        await call.answer()
        await call.message.edit_text(f"📤 Отправляю… 0/{len(targets)}")
        asyncio.create_task(self._run(call.message, payload, targets))

    # ------------------------------------------------------------ отправка
    async def _send_one(self, target: int, payload: Dict[str, Any]) -> None:
        """target — id пользователя (личка) или id группы/канала (отрицательный)."""
        if payload["kind"] == "copy":
            await self.bot.copy_message(target, payload["chat"], payload["mid"])
        else:
            await self.bot.send_message(target, payload["html"])

    async def _run(self, status, payload: Dict[str, Any], targets: List[int]) -> None:
        self._running = True
        ok_users = ok_chats = blocked = failed = 0
        delay = float(self.config["delay"])
        try:
            for i, target in enumerate(targets, 1):
                try:
                    try:
                        await self._send_one(target, payload)
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after + 1)
                        await self._send_one(target, payload)
                    except TelegramMigrateToChat as exc:
                        # группа стала супергруппой — Telegram сменил id
                        new_id = int(exc.migrate_to_chat_id)
                        self.botcfg.rename_chat(target, new_id)
                        target = new_id
                        await self._send_one(target, payload)
                    if target > 0:
                        ok_users += 1
                    else:
                        ok_chats += 1
                except TelegramForbiddenError:
                    blocked += 1
                    if target > 0:
                        self.botcfg.mark_blocked(target)
                    else:
                        # бота выгнали из группы (или ему запретили писать)
                        self.botcfg.forget_chat(target)
                except Exception as exc:
                    failed += 1
                    logger.warning("Рассылка: %s не получил (%s)", target, exc)

                if i % 25 == 0:
                    try:
                        await status.edit_text(f"📤 Отправляю… {i}/{len(targets)}")
                    except Exception:
                        pass
                await asyncio.sleep(delay)
        finally:
            self._running = False

        ok = ok_users + ok_chats
        self.db.set("last", {
            "ts": int(time.time()), "ok": ok, "ok_users": ok_users, "ok_chats": ok_chats,
            "blocked": blocked, "failed": failed,
        })
        try:
            await status.edit_text(
                f"✅ <b>Рассылка завершена</b>\n"
                f"Доставлено: <b>{ok}</b> (личка {ok_users} · чаты {ok_chats})\n"
                f"Заблокировали бота: {blocked}\nОшибки: {failed}"
            )
        except Exception:
            pass

    def stats_text(self) -> Optional[str]:
        last = self.db.get("last")
        chats = len(self.botcfg.chats()) if getattr(self, "botcfg", None) else 0
        if not last:
            return f"💬 <b>Чатов в рассылке:</b> {chats}" if chats else None
        when = time.strftime("%d.%m %H:%M", time.localtime(last["ts"]))
        extra = ""
        if "ok_chats" in last:
            extra = f" (личка {last.get('ok_users', 0)} · чаты {last.get('ok_chats', 0)})"
        return (f"📣 <b>Последняя рассылка</b> ({when}): доставлено {last['ok']}{extra}, "
                f"заблокировали {last['blocked']}, ошибок {last['failed']}\n"
                f"💬 <b>Чатов в рассылке:</b> {chats}")
