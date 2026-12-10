"""Точка входа: python main.py"""

import asyncio
import logging

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import ChatMemberUpdated

from core.botconfig import AccessGate, BotConfig
from core.builtin import CORE_COMMANDS, build_router, core_commands
from core.cfgui import build_cfg_router
from core.loader import ModuleManager
from core.settings import Settings
from core.storage import Storage

logger = logging.getLogger("bot")


async def main() -> None:
    settings = Settings.from_env()

    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if not settings.admin_ids:
        logger.warning("ADMIN_IDS пуст: команды /cfg, /modules и админские команды модулей недоступны")

    bot = Bot(
        settings.token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = Dispatcher()

    storage = Storage(settings.data_dir / "storage.json")
    # admin_ids — живой набор: BotConfig пересобирает его (ADMIN_IDS из .env + админы из настроек),
    # и все модули видят изменения сразу.
    admin_ids = set(settings.admin_ids)
    botcfg = BotConfig(storage, settings.admin_list, admin_ids)

    manager = ModuleManager(
        bot, storage, admin_ids, settings.disabled_modules,
        botcfg=botcfg, data_dir=settings.data_dir,
    )

    # Доступ: только админы и участники групп доступа (настройка «Бот → Группы доступа»)
    gate = AccessGate(botcfg)
    dp.message.middleware(gate)
    dp.callback_query.middleware(gate)

    if not botcfg.config["member_groups"]:
        logger.warning("Группы доступа не заданы: бот отвечает только админам (/cfg → Бот → Группы доступа)")

    manager.discover("modules")
    logger.info("Загружено модулей: %s", ", ".join(manager.modules) or "нет")

    # Запоминаем группы, в которые добавили бота, и исключаем те, откуда его удалили.
    broadcast_module = manager.modules.get("Broadcast")
    if broadcast_module is not None:
        async def track_bot_group_membership(event: ChatMemberUpdated) -> None:
            broadcast_module.instance.handle_membership_update(event)
        dp.my_chat_member.register(track_bot_group_membership)

    # Порядок важен: aiogram отдаёт событие первому подошедшему обработчику.
    # Сначала команды ядра и панель настроек, затем команды/кнопки модулей, и только
    # в самом конце — общий обработчик watcher'ов (он ловит всё, что не оказалось командой).
    modules_router = Router(name="modules")
    manager.register(modules_router, reserved=CORE_COMMANDS)
    cfg_router, open_panel = build_cfg_router(manager, botcfg)
    dp.include_router(build_router(manager, botcfg, open_panel))
    dp.include_router(cfg_router)
    dp.include_router(modules_router)

    me = await bot.me()
    logger.info("Бот @%s запущен", me.username)

    await manager.start_all()
    await manager.publish_commands(extra=core_commands())

    try:
        await dp.start_polling(bot)
    finally:
        await manager.stop_all()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
