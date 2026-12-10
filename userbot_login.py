"""Вход в аккаунт-юзербот (один раз): python userbot_login.py

Спросит номер телефона, код из Telegram и пароль 2FA (если есть).
Сессия сохранится в data/userbot.session — этот файл равен доступу к аккаунту, не публикуй его.
Нужны TG_API_ID и TG_API_HASH в .env (my.telegram.org → API development tools).
"""

import asyncio

from dotenv import load_dotenv


async def main() -> None:
    load_dotenv()
    from core.settings import Settings  # noqa: F401  (только чтобы подтянуть DATA_DIR из .env)
    import os
    from pathlib import Path

    from core.userbot import HAVE_TELETHON, credentials, session_path

    if not HAVE_TELETHON:
        raise SystemExit("Установи Telethon: pip install telethon")
    creds = credentials()
    if creds is None:
        raise SystemExit("В .env не заданы TG_API_ID и TG_API_HASH")

    from telethon import TelegramClient

    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(session_path(data_dir), creds[0], creds[1])
    await client.start()          # интерактивно: телефон → код → пароль
    me = await client.get_me()
    print(f"Готово: вошли как {me.first_name} (id {me.id}). Перезапусти бота.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
