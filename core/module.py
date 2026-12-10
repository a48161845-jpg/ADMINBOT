"""Базовый класс модуля и декораторы @command / @watcher."""

from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from aiogram import Bot

from .config import ModuleConfig
from .storage import ModuleDB

ACCESS_LEVELS = ("all", "chat_admin", "owner")


def command(
    name: Optional[str] = None,
    *,
    doc: str = "",
    access: str = "all",
    aliases: Tuple[str, ...] = (),
) -> Callable:
    """Объявляет команду модуля: /name (и .name).

    name   — имя команды; если не указано, берётся из имени метода без «cmd»
             (curcmd → cur).
    access — кто может вызвать: "all" (все), "chat_admin" (админы чата и
             владельцы бота), "owner" (только ADMIN_IDS).
    """

    if access not in ACCESS_LEVELS:
        raise ValueError(f"access должен быть одним из {ACCESS_LEVELS}")

    def decorator(func: Callable) -> Callable:
        func._command_meta = {  # type: ignore[attr-defined]
            "name": name, "doc": doc, "access": access, "aliases": tuple(aliases),
        }
        return func

    return decorator


def callback(prefix: str, *, access: str = "all") -> Callable:
    """Обработчик нажатий inline-кнопок: вызывается для callback_data вида «prefix:...».

    Метод получает aiogram.types.CallbackQuery. Префикс должен быть уникальным
    (например, короткое имя модуля)."""

    if access not in ACCESS_LEVELS:
        raise ValueError(f"access должен быть одним из {ACCESS_LEVELS}")

    def decorator(func: Callable) -> Callable:
        func._callback_meta = {"prefix": prefix, "access": access}  # type: ignore[attr-defined]
        return func

    return decorator


def watcher() -> Callable:
    """Метод вызывается для КАЖДОГО входящего сообщения (текст, фото и т.д.),
    которое не было обработано как команда. Нужен для автоответов."""

    def decorator(func: Callable) -> Callable:
        func._is_watcher = True  # type: ignore[attr-defined]
        return func

    return decorator


class Module:
    """Базовый класс. Положи подкласс в modules/<файл>.py — он подхватится сам.

    Что доступно внутри модуля после загрузки:
        self.bot        — aiogram.Bot
        self.db         — личное JSON-хранилище модуля: get(key, default) / set(key, value)
        self.config     — настройки (если задан в __init__ через ModuleConfig)
        self.admin_ids  — set ID владельцев бота (ADMIN_IDS из .env)
    Хуки: async on_load(), async on_unload().
    """

    name: str = ""
    description: str = ""

    config: ModuleConfig
    bot: Bot
    db: ModuleDB
    admin_ids: Set[int]          # живой набор: ADMIN_IDS из .env + админы из настроек бота
    storage: Any                 # общее хранилище (для служебных пространств имён)
    botcfg: Any                  # core.botconfig.BotConfig: реестр пользователей, права
    data_dir: Any                # папка данных (pathlib.Path)

    async def on_load(self) -> None:
        """Вызывается один раз при старте бота, когда всё уже подключено."""

    async def on_unload(self) -> None:
        """Вызывается при остановке бота."""

    def stats_text(self) -> Optional[str]:
        """Текст для общей команды /stats (HTML). None — модулю нечего показать."""
        return None

    # ------------------------------------------------------------------
    @classmethod
    def module_name(cls) -> str:
        if cls.name:
            return cls.name
        name = cls.__name__
        return name[:-3] if name.endswith("Mod") and len(name) > 3 else name

    @classmethod
    def collect(cls) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Возвращает (команды, имена_методов_watcher)."""

        commands: List[Dict[str, Any]] = []
        watchers: List[str] = []

        for attr in dir(cls):
            func = getattr(cls, attr, None)
            meta = getattr(func, "_command_meta", None)

            if meta is not None:
                cmd_name = meta["name"] or (attr[:-3] if attr.endswith("cmd") and len(attr) > 3 else attr)
                commands.append({**meta, "name": cmd_name.lower(), "attr": attr})

            if getattr(func, "_is_watcher", False):
                watchers.append(attr)

        return commands, watchers

    @classmethod
    def collect_callbacks(cls) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for attr in dir(cls):
            meta = getattr(getattr(cls, attr, None), "_callback_meta", None)
            if meta is not None:
                result.append({**meta, "attr": attr})
        return result
