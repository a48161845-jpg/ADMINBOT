"""Находит модули в папке modules/, подключает их команды и watcher'ы."""

import asyncio
import importlib
import inspect
import logging
import pkgutil
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import BotCommand, BotCommandScopeDefault, CallbackQuery, Message, User, Chat

from .module import Module
from .storage import Storage
from .utils import COMMAND_PREFIXES

logger = logging.getLogger(__name__)

DENIED = "⛔ Эта команда доступна только администраторам."


@dataclass
class LoadedModule:
    instance: Module
    name: str
    commands: List[dict]
    watchers: List[str]
    source: str
    callbacks: List[dict] = field(default_factory=list)


@dataclass
class ModuleManager:
    bot: Bot
    storage: Storage
    admin_ids: Set[int]
    disabled: Set[str] = field(default_factory=set)
    modules: Dict[str, LoadedModule] = field(default_factory=dict)
    failed: Dict[str, str] = field(default_factory=dict)
    botcfg: object = None
    data_dir: Path = Path("data")
    _command_owner: Dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------ поиск
    def discover(self, package: str = "modules") -> None:
        """Импортирует каждый файл/пакет из modules/ и создаёт модули."""

        pkg = importlib.import_module(package)

        for info in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda i: i.name):
            if info.name.startswith("_"):
                continue

            if info.name.lower() in self.disabled:
                logger.info("Модуль %s отключён (DISABLED_MODULES)", info.name)
                continue

            full = f"{package}.{info.name}"

            try:
                mod = importlib.import_module(full)
            except Exception as exc:
                # один сломанный модуль не должен ронять весь бот
                logger.exception("Не удалось импортировать %s", full)
                self.failed[info.name] = f"{type(exc).__name__}: {exc}"
                continue

            classes = [
                obj for _, obj in inspect.getmembers(mod, inspect.isclass)
                if issubclass(obj, Module) and obj is not Module
                and obj.__module__ == mod.__name__
            ]

            if not classes:
                logger.warning("В %s нет класса-наследника Module", full)
                self.failed[info.name] = "нет класса-наследника Module"
                continue

            for cls in classes:
                self._instantiate(cls, full)

    def _instantiate(self, cls: type, source: str) -> None:
        name = cls.module_name()

        if name.lower() in self.disabled:
            return

        if name in self.modules:
            logger.error("Модуль с именем %s уже загружен — %s пропущен", name, source)
            self.failed[source] = f"имя {name} уже занято"
            return

        try:
            instance: Module = cls()
            instance.bot = self.bot
            instance.admin_ids = self.admin_ids
            instance.storage = self.storage
            instance.botcfg = self.botcfg
            instance.data_dir = self.data_dir
            instance.db = self.storage.namespace(name)

            if getattr(instance, "config", None) is not None:
                instance.config.bind(instance.db, name)

            commands, watchers = cls.collect()
            callbacks = cls.collect_callbacks()
        except Exception as exc:
            logger.exception("Не удалось создать модуль %s", name)
            self.failed[name] = f"{type(exc).__name__}: {exc}"
            return

        self.modules[name] = LoadedModule(instance, name, commands, watchers, source, callbacks)

    # ------------------------------------------------------ регистрация
    def register(self, router: Router, reserved: Set[str]) -> None:
        """Вешает команды модулей на router, затем один общий обработчик
        для watcher'ов (он должен регистрироваться последним)."""

        for loaded in self.modules.values():
            for cmd in loaded.commands:
                names = [cmd["name"], *cmd["aliases"]]
                taken = [n for n in names if n in self._command_owner or n in reserved]

                if taken:
                    logger.error(
                        "Команда(ы) %s из модуля %s уже заняты — пропускаю",
                        ", ".join(taken), loaded.name,
                    )
                    continue

                for n in names:
                    self._command_owner[n] = loaded.name

                handler = self._make_command_handler(loaded, cmd)
                router.message.register(handler, Command(*names, prefix=COMMAND_PREFIXES))

            for cb in loaded.callbacks:
                router.callback_query.register(
                    self._make_callback_handler(loaded, cb),
                    F.data.startswith(cb["prefix"] + ":"),
                )

        router.message.register(self._dispatch_watchers)

    def _make_command_handler(self, loaded: LoadedModule, cmd: dict):
        method = getattr(loaded.instance, cmd["attr"])
        access = cmd["access"]

        async def handler(message: Message):
            if not await self.has_access(message, access):
                await message.reply(DENIED)
                return

            try:
                await method(message)
            except Exception:
                logger.exception("Ошибка в команде /%s модуля %s", cmd["name"], loaded.name)
                try:
                    await message.reply("❌ Внутренняя ошибка модуля. Подробности в логах бота.")
                except Exception:
                    pass

        return handler

    def _make_callback_handler(self, loaded: LoadedModule, cb: dict):
        method = getattr(loaded.instance, cb["attr"])
        access = cb["access"]

        async def handler(call: CallbackQuery):
            chat = call.message.chat if call.message else None
            if not await self.has_access_user(call.from_user, chat, access):
                await call.answer("⛔ Нет доступа", show_alert=True)
                return
            try:
                await method(call)
            except Exception:
                logger.exception("Ошибка callback %s модуля %s", cb["prefix"], loaded.name)
                try:
                    await call.answer("❌ Внутренняя ошибка", show_alert=True)
                except Exception:
                    pass

        return handler

    async def has_access(self, message: Message, access: str) -> bool:
        return await self.has_access_user(message.from_user, message.chat, access)

    async def has_access_user(self, user: Optional[User], chat: Optional[Chat], access: str) -> bool:
        if access == "all":
            return True
        if user is None:
            return False
        if user.id in self.admin_ids:
            return True
        if access == "owner" or chat is None:
            return False

        # chat_admin: админ группы (в личке с ботом — сам пользователь)
        if chat.type == "private":
            return True
        try:
            member = await self.bot.get_chat_member(chat.id, user.id)
            return member.status in ("creator", "administrator")
        except Exception:
            return False

    async def _dispatch_watchers(self, message: Message) -> None:
        """Все watcher'ы всех модулей — параллельно, ошибки изолированы."""

        async def run(loaded: LoadedModule, attr: str):
            try:
                await getattr(loaded.instance, attr)(message)
            except Exception:
                logger.exception("Ошибка watcher %s.%s", loaded.name, attr)

        jobs = [
            run(loaded, attr)
            for loaded in self.modules.values()
            for attr in loaded.watchers
        ]

        if jobs:
            await asyncio.gather(*jobs)

    # ---------------------------------------------------------- жизненный цикл
    async def start_all(self) -> None:
        for name, loaded in list(self.modules.items()):
            try:
                await loaded.instance.on_load()
            except Exception as exc:
                logger.exception("on_load упал у модуля %s — модуль отключён", name)
                self.failed[name] = f"on_load: {type(exc).__name__}: {exc}"
                del self.modules[name]

    async def stop_all(self) -> None:
        for loaded in self.modules.values():
            try:
                await loaded.instance.on_unload()
            except Exception:
                logger.exception("on_unload упал у модуля %s", loaded.name)

    # ------------------------------------------------------------ меню команд
    def public_commands(self) -> List[BotCommand]:
        result = []

        for loaded in self.modules.values():
            for cmd in loaded.commands:
                if cmd["access"] != "all" or not re.fullmatch(r"[a-z0-9_]{1,32}", cmd["name"]):
                    continue

                first = (cmd["doc"] or "").strip().splitlines()[0] if cmd["doc"] else ""
                first = re.sub(r"^[/.]\w+\s*", "", first)       # убрать «/cur »
                desc = first.lstrip("—- ").strip()[:256] or loaded.name

                result.append(BotCommand(command=cmd["name"], description=desc if len(desc) >= 3 else loaded.name))

        return result[:100]   # лимит Telegram

    async def publish_commands(self, extra: Optional[List[BotCommand]] = None) -> None:
        commands = (extra or []) + self.public_commands()
        try:
            await self.bot.set_my_commands(commands[:100], scope=BotCommandScopeDefault())
        except Exception:
            logger.exception("Не удалось обновить меню команд")
