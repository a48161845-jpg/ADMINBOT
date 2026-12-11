"""Панель настроек на inline-кнопках: /cfg (в личке с ботом).

Корень → «Бот» (общие настройки) или модуль → список настроек → одна настройка:
переключатели для да/нет, кнопки для выбора из списка, «➕ Добавить / ➖ Удалить»
для списков и «✏️ Изменить» для остального (значение присылается следующим сообщением).
"""

import html
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .botconfig import BotConfig, looks_like_command
from .config import ConfigValue, ModuleConfig
from .loader import ModuleManager
from .utils import escape_html, quote
from .validators import Boolean, Choice, Series, ValidationError

logger = logging.getLogger(__name__)

PAGE_SIZE = 8
INPUT_TTL = 300          # секунд на ввод значения


def title_of(cv: ConfigValue) -> str:
    first = (cv.doc or cv.key).strip().splitlines()[0]
    head = first.split(" — ")[0].split(". ")[0].strip(" .")
    return head or cv.key


def show_value(cv: ConfigValue, value: Any, *, limit: int = 1500) -> str:
    if cv.validator.hidden:
        return "<i>задано</i>" if value else "<i>не задано</i>"
    if isinstance(value, bool):
        return "✅ да" if value else "❌ нет"
    if isinstance(value, (list, tuple)):
        if not value:
            return "<i>пусто</i>"
        out, size = [], 0
        for i, v in enumerate(value, 1):
            line = f"{i}. <code>{escape_html(v)}</code>"
            size += len(line)
            if size > limit:
                out.append(f"… ещё {len(value) - i + 1}")
                break
            out.append(line)
        return "\n" + "\n".join(out)
    if value == "":
        return "<i>пусто</i>"
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"<code>{escape_html(text)}</code>"


def short_value(cv: ConfigValue, value: Any) -> str:
    if cv.validator.hidden:
        return "•••" if value else "—"
    if isinstance(value, bool):
        return "✅" if value else "❌"
    if isinstance(value, (list, tuple)):
        return f"{len(value)} шт."
    text = str(value).replace("\n", " ")
    if text == "":
        return "—"
    return text if len(text) <= 16 else text[:15] + "…"


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text[:60], callback_data=data)


def _is_list(cv: ConfigValue) -> bool:
    return isinstance(cv.validator, Series)


def build_cfg_router(manager: ModuleManager, botcfg: BotConfig):
    """Возвращает (router, open_panel): роутер с кнопками и функцию открытия панели."""
    router = Router(name="cfgui")

    # uid → {"target", "key", "mode": "set"|"add", "chat", "msg", "ts"}
    pending: Dict[int, Dict[str, Any]] = {}

    # ------------------------------------------------------------- цели
    def targets() -> List[Tuple[str, str, ModuleConfig]]:
        result = [("Bot", "🤖 Бот (общие)", botcfg.config)]
        for loaded in manager.modules.values():
            cfg = getattr(loaded.instance, "config", None)
            if cfg is not None:
                result.append((loaded.name, f"🧩 {loaded.name}", cfg))
        return result

    def target_by_index(ti: int):
        items = targets()
        return items[ti] if 0 <= ti < len(items) else None

    def target_index(name: str) -> int:
        for i, (n, _, _) in enumerate(targets()):
            if n == name:
                return i
        return -1

    def key_at(cfg: ModuleConfig, ki: int) -> Optional[ConfigValue]:
        defs = list(cfg.definitions())
        return defs[ki] if 0 <= ki < len(defs) else None

    def key_index(cfg: ModuleConfig, key: str) -> int:
        for i, cv in enumerate(cfg.definitions()):
            if cv.key == key:
                return i
        return -1

    # ------------------------------------------------------------- экраны
    def root_screen():
        rows = [[_btn(label, f"c:m:{i}:0")] for i, (_, label, _) in enumerate(targets())]
        rows.append([_btn("✖ Закрыть", "c:close")])
        text = ("⚙️ <b>Настройки</b>\n\nВыбери, что настраивать. Значения меняются кнопками; "
                "для текста и списков бот попросит прислать значение сообщением.")
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def module_screen(ti: int, page: int):
        name, label, cfg = targets()[ti]
        defs = list(cfg.definitions())
        pages = max(1, (len(defs) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        chunk = defs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

        rows = []
        for cv in chunk:
            ki = key_index(cfg, cv.key)
            rows.append([_btn(f"{title_of(cv)} · {short_value(cv, cfg[cv.key])}", f"c:k:{ti}:{ki}")])
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(_btn("◀️", f"c:m:{ti}:{page - 1}"))
            nav.append(_btn(f"{page + 1}/{pages}", f"c:m:{ti}:{page}"))
            if page < pages - 1:
                nav.append(_btn("▶️", f"c:m:{ti}:{page + 1}"))
            rows.append(nav)
        rows.append([_btn("◀️ Назад", "c:r")])
        text = f"⚙️ <b>{escape_html(label)}</b>\nНажми на настройку, чтобы посмотреть и изменить."
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def key_screen(ti: int, ki: int, notice: str = ""):
        name, label, cfg = targets()[ti]
        cv = key_at(cfg, ki)
        page = ki // PAGE_SIZE
        rows = []

        v = cv.validator
        value = cfg[cv.key]

        if isinstance(v, Boolean):
            rows.append([_btn("❌ Выключить" if value else "✅ Включить", f"c:t:{ti}:{ki}")])
        elif isinstance(v, Choice):
            opts = [_btn(("● " if str(o) == str(value) else "") + str(o), f"c:o:{ti}:{ki}:{oi}")
                    for oi, o in enumerate(v.options)]
            rows += [opts[i:i + 2] for i in range(0, len(opts), 2)]
        elif _is_list(cv):
            rows.append([_btn("➕ Добавить", f"c:a:{ti}:{ki}"), _btn("➖ Удалить", f"c:dl:{ti}:{ki}")])
            rows.append([_btn("✏️ Заменить весь список", f"c:e:{ti}:{ki}")])
        else:
            rows.append([_btn("✏️ Изменить", f"c:e:{ti}:{ki}")])

        rows.append([_btn("↩️ Сбросить", f"c:z:{ti}:{ki}"), _btn("◀️ Назад", f"c:m:{ti}:{page}")])

        text = (
            f"⚙️ <b>{escape_html(label)} → {escape_html(title_of(cv))}</b>\n\n"
            f"{quote(escape_html(cv.doc), expandable=len(cv.doc) > 250)}\n\n"
            f"<b>Сейчас:</b> {show_value(cv, value)}\n"
            f"<i>Тип: {escape_html(v.kind)}</i>"
        )
        if cv.main_only:
            text += "\n🔒 Меняет только главный админ."
        if notice:
            text = notice + "\n\n" + text
        return text[:4000], InlineKeyboardMarkup(inline_keyboard=rows)

    def delete_screen(ti: int, ki: int):
        _, label, cfg = targets()[ti]
        cv = key_at(cfg, ki)
        items = list(cfg[cv.key])
        rows = []
        for i, item in enumerate(items[:40]):
            rows.append([_btn(f"🗑 {i + 1}. {str(item)[:48]}", f"c:dx:{ti}:{ki}:{i}")])
        rows.append([_btn("◀️ Назад", f"c:k:{ti}:{ki}")])
        text = f"➖ <b>{escape_html(title_of(cv))}</b>\nВыбери элемент для удаления:" if items else "Список пуст."
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def edit(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
        try:
            await call.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.warning("edit_text не удался: %s", exc)

    # ------------------------------------------------------------- права
    def is_admin(uid: int) -> bool:
        return botcfg.is_admin(uid)

    def can_edit(uid: int, cv: ConfigValue) -> bool:
        return botcfg.is_main(uid) if cv.main_only else botcfg.is_admin(uid)

    # ------------------------------------------------------------- открыть панель
    async def open_panel(message: Message) -> None:
        text, kb = root_screen()
        await message.answer(text, reply_markup=kb)

    # ------------------------------------------------------------- callbacks
    @router.callback_query(F.data.startswith("c:"))
    async def on_callback(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            await call.answer("⛔ Только для админов", show_alert=True)
            return
        if call.message is None:
            await call.answer()
            return

        parts = call.data.split(":")
        action = parts[1]
        uid = call.from_user.id

        try:
            if action == "close":
                pending.pop(uid, None)
                await call.message.delete()
                await call.answer()
                return

            if action == "r":
                pending.pop(uid, None)
                await edit(call, *root_screen())
                await call.answer()
                return

            if action == "x":                       # отмена ввода
                p = pending.pop(uid, None)
                if p:
                    await edit(call, *key_screen(p["ti"], p["ki"]))
                await call.answer("Отменено")
                return

            ti = int(parts[2])
            tgt = target_by_index(ti)
            if tgt is None:
                await call.answer("Список изменился, открой /cfg заново", show_alert=True)
                return
            _, label, cfg = tgt

            if action == "m":
                pending.pop(uid, None)
                await edit(call, *module_screen(ti, int(parts[3])))
                await call.answer()
                return

            ki = int(parts[3])
            cv = key_at(cfg, ki)
            if cv is None:
                await call.answer("Настройка не найдена", show_alert=True)
                return

            if action == "k":
                pending.pop(uid, None)
                await edit(call, *key_screen(ti, ki))
                await call.answer()
                return

            if not can_edit(uid, cv):
                await call.answer("🔒 Это может менять только главный админ", show_alert=True)
                return

            if action == "t":
                cfg[cv.key] = not bool(cfg[cv.key])
                await edit(call, *key_screen(ti, ki))
                await call.answer("Включено" if cfg[cv.key] else "Выключено")

            elif action == "o":
                option = cv.validator.options[int(parts[4])]
                cfg[cv.key] = option
                await edit(call, *key_screen(ti, ki))
                await call.answer("Сохранено")

            elif action == "z":
                cfg.reset(cv.key)
                await edit(call, *key_screen(ti, ki))
                await call.answer("Сброшено")

            elif action in ("e", "a"):
                pending[uid] = {
                    "ti_name": tgt[0], "key": cv.key, "mode": "set" if action == "e" else "add",
                    "chat": call.message.chat.id, "msg": call.message.message_id, "ts": time.time(),
                    "ti": ti, "ki": ki,
                }
                if action == "a":
                    hint = "Пришли элемент(ы) для добавления"
                elif _is_list(cv):
                    hint = "Пришли новый список целиком (каждый элемент с новой строки)"
                else:
                    hint = "Пришли новое значение"
                if cv.validator.hidden:
                    hint += " (сообщение с секретом я удалю)"
                kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("✖ Отмена", "c:x")]])
                await edit(
                    call,
                    f"✏️ <b>{escape_html(title_of(cv))}</b>\n\n{hint} следующим сообщением.\n\n"
                    f"<i>Тип: {escape_html(cv.validator.kind)}</i>",
                    kb,
                )
                await call.answer()

            elif action == "dl":
                await edit(call, *delete_screen(ti, ki))
                await call.answer()

            elif action == "dx":
                items = list(cfg[cv.key])
                idx = int(parts[4])
                if 0 <= idx < len(items):
                    removed = items.pop(idx)
                    cfg[cv.key] = items
                    await call.answer(f"Удалено: {str(removed)[:40]}")
                else:
                    await call.answer("Уже удалено")
                await edit(call, *(delete_screen(ti, ki) if items else key_screen(ti, ki)))

            else:
                await call.answer()

        except ValidationError as exc:
            await call.answer(f"❌ {exc}", show_alert=True)
        except Exception:
            logger.exception("Ошибка в панели настроек (%s)", call.data)
            try:
                await call.answer("❌ Ошибка, подробности в логах", show_alert=True)
            except Exception:
                pass

    # ------------------------------------------------------------- ввод значения
    async def has_pending(message: Message) -> bool:
        user = message.from_user
        if user is None or user.id not in pending or not message.text:
            return False
        p = pending[user.id]
        if time.time() - p["ts"] > INPUT_TTL:
            pending.pop(user.id, None)
            return False
        if message.chat.id != p["chat"] or looks_like_command(message.text):
            return False
        return True

    @router.message(F.chat.type == "private", has_pending)
    async def on_input(message: Message):
        uid = message.from_user.id
        p = pending[uid]
        ti = target_index(p["ti_name"])
        tgt = target_by_index(ti) if ti >= 0 else None
        if tgt is None:
            pending.pop(uid, None)
            await message.reply("❌ Настройка не найдена, открой /cfg заново.")
            return
        _, _, cfg = tgt
        ki = key_index(cfg, p["key"])
        cv = key_at(cfg, ki)

        if cv is None or not can_edit(uid, cv):
            pending.pop(uid, None)
            await message.reply("🔒 Это может менять только главный админ.")
            return

        text = message.text
        try:
            if p["mode"] == "add":
                new_items = cv.validator.validate(text)
                merged = list(cfg[cv.key]) + [i for i in new_items if i not in cfg[cv.key]]
                cfg[cv.key] = merged
            else:
                cfg.set_from_text(cv.key, text)
        except ValidationError as exc:
            await message.reply(f"❌ {escape_html(exc)}\nПопробуй ещё раз или нажми «Отмена».")
            return

        pending.pop(uid, None)

        if cv.validator.hidden:
            try:
                await message.delete()
            except Exception:
                pass

        screen_text, kb = key_screen(ti, ki, notice="✅ <b>Сохранено</b>")
        try:
            await message.bot.edit_message_text(
                screen_text, chat_id=p["chat"], message_id=p["msg"], reply_markup=kb,
            )
        except TelegramBadRequest:
            await message.answer(screen_text, reply_markup=kb)

    return router, open_panel
