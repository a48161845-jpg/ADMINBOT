# -*- coding: utf-8 -*-
"""
Broadcast — рассылка всем, кто пользовался ботом в личке.

  /broadcast <текст>     — текст читается вместе с форматированием (жирный, курсив, цитата,
                           спойлер, ссылки, премиум-эмодзи): внутри он превращается в HTML,
                           а не в «звёздочки».
  /broadcast (ответом на сообщение) — сообщение копируется как есть: с фото, видео, файлами
                           и любым оформлением.

Перед отправкой бот показывает превью и спрашивает: всем / только мне / отмена.
Доступно админам бота (/рассылка — то же самое).

Важно: Telegram разрешает ботам отправлять кастомные (премиум) эмодзи только если у бота
куплен дополнительный username на Fragment. Иначе вместо них придёт обычный эмодзи.
"""

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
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
    def _recipients(self) -> List[int]:
        users = self.botcfg.users()
        return [int(uid) for uid, u in users.items() if u.get("pm") and not u.get("blocked")]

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
        doc="/broadcast <текст> или ответом на сообщение — рассылка пользователям бота",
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
        total = len(self._recipients())
        await message.answer(
            f"👆 Так будет выглядеть рассылка. Получателей: <b>{total}</b>.\nОтправить?",
            reply_markup=_kb(
                [_b(f"✅ Всем ({total})", f"{PFX}:all"), _b("🧪 Только мне", f"{PFX}:me")],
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
        targets = [uid] if action == "me" else self._recipients()
        await call.answer()
        await call.message.edit_text(f"📤 Отправляю… 0/{len(targets)}")
        asyncio.create_task(self._run(call.message, payload, targets))

    # ------------------------------------------------------------ отправка
    async def _send_one(self, uid: int, payload: Dict[str, Any]) -> None:
        if payload["kind"] == "copy":
            await self.bot.copy_message(uid, payload["chat"], payload["mid"])
        else:
            await self.bot.send_message(uid, payload["html"])

    async def _run(self, status, payload: Dict[str, Any], targets: List[int]) -> None:
        self._running = True
        ok = blocked = failed = 0
        delay = float(self.config["delay"])
        try:
            for i, uid in enumerate(targets, 1):
                try:
                    try:
                        await self._send_one(uid, payload)
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after + 1)
                        await self._send_one(uid, payload)
                    ok += 1
                except TelegramForbiddenError:
                    blocked += 1
                    self.botcfg.mark_blocked(uid)
                except Exception as exc:
                    failed += 1
                    logger.warning("Рассылка: %s не получил (%s)", uid, exc)

                if i % 25 == 0:
                    try:
                        await status.edit_text(f"📤 Отправляю… {i}/{len(targets)}")
                    except Exception:
                        pass
                await asyncio.sleep(delay)
        finally:
            self._running = False

        self.db.set("last", {"ts": int(time.time()), "ok": ok, "blocked": blocked, "failed": failed})
        try:
            await status.edit_text(
                f"✅ <b>Рассылка завершена</b>\nДоставлено: <b>{ok}</b>\n"
                f"Заблокировали бота: {blocked}\nОшибки: {failed}"
            )
        except Exception:
            pass

    def stats_text(self) -> Optional[str]:
        last = self.db.get("last")
        if not last:
            return None
        when = time.strftime("%d.%m %H:%M", time.localtime(last["ts"]))
        return (f"📣 <b>Последняя рассылка</b> ({when}): доставлено {last['ok']}, "
                f"заблокировали {last['blocked']}, ошибок {last['failed']}")
