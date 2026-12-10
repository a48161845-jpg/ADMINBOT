"""Встроенные команды ядра: /start, /help, /modules, /cfg, /stats."""

import logging
from typing import List

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand, Message

from .botconfig import BotConfig
from .cfgui import show_value as _show
from .loader import DENIED, ModuleManager
from .utils import COMMAND_PREFIXES, escape_html, get_args_raw
from .validators import ValidationError

logger = logging.getLogger(__name__)

CORE_COMMANDS = {"start", "help", "modules", "cfg", "stats"}

CFG_USAGE = (
    "⚙️ <b>Настройки</b>\n\n"
    "<code>/cfg</code> — панель с кнопками (в личке с ботом)\n"
    "<code>/cfg Бот</code> — общие настройки бота (так же, как у модулей)\n"
    "<code>/cfg Модуль</code> — все настройки модуля\n"
    "<code>/cfg Модуль ключ</code> — одна настройка\n"
    "<code>/cfg Модуль ключ значение</code> — изменить\n"
    "<code>/cfg reset Модуль ключ</code> — вернуть значение по умолчанию\n\n"
    "Для списков — каждый элемент с новой строки."
)


def _split1(text: str):
    """«слово остальное» → (слово, остальное); разделитель — любой пробел или перевод строки."""
    parts = text.strip().split(None, 1)
    return (parts[0] if parts else ""), (parts[1] if len(parts) > 1 else "")


def core_commands() -> List[BotCommand]:
    return [
        BotCommand(command="start", description="О боте"),
        BotCommand(command="help", description="Список команд всех модулей"),
    ]


def build_router(manager: ModuleManager, botcfg: BotConfig, open_panel) -> Router:
    router = Router(name="core")

    class _BotTarget:
        """Общие настройки бота выглядят для /cfg как обычный модуль."""
        name = "Бот"
        instance = type("I", (), {"config": botcfg.config})()

    def find_module(name: str):
        if name.lower() in ("бот", "bot"):
            return _BotTarget
        for loaded in manager.modules.values():
            if loaded.name.lower() == name.lower():
                return loaded
        return None

    @router.message(Command("start", prefix=COMMAND_PREFIXES))
    async def start(message: Message):
        await message.reply(
            "👋 Привет! Я бот с модулями.\n"
            "Команды всех модулей — /help.\n"
            "Проценты по отчёту: ответь на отчёт командой <code>.%</code>."
        )

    @router.message(Command("help", prefix=COMMAND_PREFIXES))
    async def help_(message: Message):
        if not manager.modules:
            await message.reply("Ни один модуль не загружен.")
            return

        blocks = []
        for loaded in manager.modules.values():
            doc = (loaded.instance.description or (type(loaded.instance).__doc__ or "")).strip().splitlines()
            title = f"<b>{escape_html(loaded.name)}</b>" + (f" — {escape_html(doc[0])}" if doc else "")
            rows = [title]

            for cmd in sorted(loaded.commands, key=lambda c: c["name"]):
                if cmd["access"] != "all":
                    continue
                text = (cmd["doc"] or "").strip().splitlines()
                rows.append(escape_html(text[0]) if text else f"/{cmd['name']}")

            blocks.append("\n".join(rows))

        text = "\n\n".join(blocks)
        for i in range(0, len(text), 4000):      # лимит Telegram — 4096 символов
            await message.reply(text[i:i + 4000])

    @router.message(Command("modules", prefix=COMMAND_PREFIXES))
    async def modules(message: Message):
        if not await manager.has_access(message, "owner"):
            await message.reply(DENIED)
            return

        lines = ["🧩 <b>Модули</b>"]
        for loaded in manager.modules.values():
            names = ", ".join(f"/{c['name']}" for c in loaded.commands) or "—"
            lines.append(
                f"✅ <b>{escape_html(loaded.name)}</b> "
                f"<i>({escape_html(loaded.source)})</i>\n   команды: {escape_html(names)}"
                f"\n   watcher: {'да' if loaded.watchers else 'нет'}"
            )
        for name, reason in manager.failed.items():
            lines.append(f"❌ <b>{escape_html(name)}</b>: {escape_html(reason)}")

        await message.reply("\n".join(lines))

    @router.message(Command("cfg", prefix=COMMAND_PREFIXES))
    async def cfg(message: Message):
        if not await manager.has_access(message, "owner"):
            await message.reply(DENIED)
            return

        raw = get_args_raw(message)

        if not raw:
            if message.chat.type == "private":
                await open_panel(message)
                return
            configurable = [m.name for m in manager.modules.values()
                            if getattr(m.instance, "config", None) is not None]
            listing = "\n".join(f"• <code>{escape_html(n)}</code>" for n in configurable) or "нет"
            await message.reply(
                "⚙️ Панель с кнопками открывается в <b>личке с ботом</b>: напиши ему /cfg.\n\n"
                + CFG_USAGE + "\n\n<b>Модули с настройками:</b>\n" + listing
            )
            return

        head, rest = _split1(raw)
        reset = head.lower() == "reset"
        if reset:
            head, rest = _split1(rest)

        loaded = find_module(head)
        config = getattr(loaded.instance, "config", None) if loaded else None

        if loaded is None or config is None:
            await message.reply(f"❌ Модуль «{escape_html(head)}» не найден или у него нет настроек.")
            return

        rest = rest.strip()

        # /cfg Модуль → все настройки
        if not rest:
            rows = [f"⚙️ <b>{escape_html(loaded.name)}</b>"]
            for cv in config.definitions():
                doc = escape_html(cv.doc.splitlines()[0]) if cv.doc else ""
                rows.append(
                    f"\n<b>{escape_html(cv.key)}</b> = {_show(cv, config[cv.key])}"
                    f"\n<i>{doc}</i>"
                )
            text = "\n".join(rows)
            for i in range(0, len(text), 4000):
                await message.reply(text[i:i + 4000])
            return

        key_raw, value_raw = _split1(rest)
        key = next((cv.key for cv in config.definitions() if cv.key.lower() == key_raw.lower()), None)

        if key is None:
            await message.reply(f"❌ Нет настройки «{escape_html(key_raw)}».")
            return

        cv = next(c for c in config.definitions() if c.key == key)

        if cv.main_only and not botcfg.is_main(message.from_user.id):
            await message.reply("🔒 Эту настройку может менять только главный админ.")
            return

        if reset:
            config.reset(key)
            await message.reply(f"↩️ <b>{escape_html(key)}</b> сброшено: {_show(cv, config[key])}")
            return

        value_raw = value_raw.strip()

        # /cfg Модуль ключ → показать
        if not value_raw:
            await message.reply(
                f"<b>{escape_html(key)}</b> = {_show(cv, config[key])}\n\n"
                f"{escape_html(cv.doc)}\n\n<i>Тип: {escape_html(cv.validator.kind)}</i>"
            )
            return

        try:
            config.set_from_text(key, value_raw)
        except ValidationError as exc:
            await message.reply(f"❌ {escape_html(key)}: {escape_html(exc)}")
            return

        if cv.validator.hidden:
            try:                                   # не оставляем ключ в истории чата
                await message.delete()
            except Exception:
                pass
            await message.answer(f"✅ <b>{escape_html(key)}</b> сохранено.")
            return

        await message.reply(f"✅ <b>{escape_html(key)}</b> = {_show(cv, config[key])}")

    @router.message(Command("stats", prefix=COMMAND_PREFIXES))
    async def stats(message: Message):
        if not await manager.has_access(message, "owner"):
            await message.reply(DENIED)
            return

        users = botcfg.users()
        pm = [u for u in users.values() if u.get("pm") and not u.get("blocked")]
        lines = [
            "📊 <b>Статистика бота</b>",
            f"Пользователей: <b>{len(users)}</b>, доступны для рассылки в ЛС: <b>{len(pm)}</b>",
        ]

        top = sorted(users.items(), key=lambda kv: kv[1].get("uses", 0), reverse=True)[:10]
        top = [(uid, u) for uid, u in top if u.get("uses", 0) > 0]
        if top:
            lines.append("\n🏆 <b>Кто чаще всего пользуется ботом</b> (команды):")
            for i, (uid, u) in enumerate(top, 1):
                uname = f" @{escape_html(u['username'])}" if u.get("username") else ""
                lines.append(
                    f"{i}. <a href=\"tg://user?id={uid}\">{escape_html(u.get('name') or uid)}</a>{uname} — {u['uses']}"
                )

        cmds = sorted(botcfg.command_usage().items(), key=lambda kv: kv[1], reverse=True)[:8]
        if cmds:
            lines.append("\n⌨️ <b>Популярные команды</b>")
            lines.append(", ".join(f"/{escape_html(n)} — {c}" for n, c in cmds))

        for loaded in manager.modules.values():
            try:
                extra = loaded.instance.stats_text()
            except Exception:
                logger.exception("stats_text упал у %s", loaded.name)
                continue
            if extra:
                lines.append("\n" + extra)

        text = "\n".join(lines)
        for i in range(0, len(text), 4000):
            await message.reply(text[i:i + 4000])

    return router
