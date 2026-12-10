"""Юзербот (обычный аккаунт Telegram через Telethon) — читает историю чатов.

Нужен для модуля «Leads»: Bot API не умеет читать историю группы, а аккаунт — умеет.

Настройка (один раз):
    1. https://my.telegram.org → API development tools → api_id и api_hash
    2. в .env:  TG_API_ID=...   TG_API_HASH=...
    3. python userbot_login.py   — вход в аккаунт (номер, код, пароль 2FA); сессия сохранится в data/
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

try:  # Telethon необязателен: без него модуль «Leads» просто не работает
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError, SessionPasswordNeededError
    from telethon.tl.types import User
    HAVE_TELETHON = True
except ImportError:  # pragma: no cover
    TelegramClient = None  # type: ignore[assignment]
    SessionPasswordNeededError = Exception  # type: ignore[assignment,misc]
    HAVE_TELETHON = False


class UserBotError(Exception):
    """Понятная пользователю ошибка (показывается в чате)."""


def session_path(data_dir: Path) -> str:
    return os.environ.get("USERBOT_SESSION") or str(Path(data_dir) / "userbot")


def credentials() -> Optional[tuple]:
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if api_id.isdigit() and api_hash:
        return int(api_id), api_hash
    return None


class UserBot:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.client: Any = None
        self.me: Any = None
        self.ready = False
        self.reason = "не запущен"
        self._titles: Dict[int, str] = {}
        self._warmed = False
        self._qr_login: Any = None
        self.lock = asyncio.Lock()       # один сканирующий запрос за раз (бережём лимиты)

    # ------------------------------------------------------------ жизненный цикл
    async def start(self) -> bool:
        if not HAVE_TELETHON:
            self.reason = "не установлен Telethon (pip install telethon)"
            return False
        creds = credentials()
        if creds is None:
            self.reason = "в .env не заданы TG_API_ID и TG_API_HASH"
            return False

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(session_path(self.data_dir), creds[0], creds[1])
        try:
            await self.client.connect()
            if not await self.client.is_user_authorized():
                self.reason = "аккаунт не авторизован — запусти: python userbot_login.py"
                await self.client.disconnect()
                return False
            self.me = await self.client.get_me()
        except Exception as exc:
            logger.exception("Не удалось подключить юзербота")
            self.reason = f"ошибка подключения: {type(exc).__name__}: {exc}"
            return False

        self.ready, self.reason = True, "ok"
        logger.info("Юзербот подключён: %s (id %s)", getattr(self.me, "first_name", ""), self.me.id)
        asyncio.create_task(self._warm())
        return True

    async def begin_qr_login(self) -> str:
        """Начать QR-вход. Возвращает URL для QR-кода; код/пароль бот не запрашивает."""
        if not HAVE_TELETHON:
            raise UserBotError("Не установлен Telethon (pip install telethon).")
        creds = credentials()
        if creds is None:
            raise UserBotError("Сначала укажи TG_API_ID и TG_API_HASH в .env.")

        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(session_path(self.data_dir), creds[0], creds[1])
        try:
            await self.client.connect()
            if await self.client.is_user_authorized():
                self.me = await self.client.get_me()
                self.ready, self.reason = True, "ok"
                self._qr_login = None
                asyncio.create_task(self._warm())
                return ""
            self._qr_login = await self.client.qr_login()
            self.ready = False
            self.reason = "ожидание подтверждения QR-входа"
            return self._qr_login.url
        except Exception as exc:
            self.reason = f"ошибка QR-входа: {type(exc).__name__}: {exc}"
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self._qr_login = None
            raise UserBotError(self.reason)

    async def check_qr_login(self) -> bool:
        """Проверить QR-вход. True — аккаунт подключён, False — ждём сканирования."""
        if self.client is None or self._qr_login is None:
            raise UserBotError("QR-вход не запущен. Начни подключение заново.")
        try:
            await self._qr_login.wait(timeout=1)
        except asyncio.TimeoutError:
            return False
        except SessionPasswordNeededError:
            await self.cancel_qr_login()
            raise UserBotError(
                "На аккаунте включена двухэтапная проверка. Для безопасности введи пароль "
                "локально на сервере командой `python userbot_login.py` — не отправляй его боту."
            )
        except Exception as exc:
            raise UserBotError(f"Не удалось подтвердить QR-вход: {type(exc).__name__}: {exc}")

        self.me = await self.client.get_me()
        self.ready, self.reason = True, "ok"
        self._qr_login = None
        logger.info("Юзербот подключён через QR: %s (id %s)", getattr(self.me, "first_name", ""), self.me.id)
        asyncio.create_task(self._warm())
        return True

    async def cancel_qr_login(self) -> None:
        self._qr_login = None
        if self.client is not None and not self.ready:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
        self.reason = "QR-вход отменён"

    async def stop(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.ready = False

    async def _warm(self) -> None:
        """Подгружаем диалоги, чтобы Telethon знал access_hash чатов по их ID."""
        try:
            await self.client.get_dialogs()
            self._warmed = True
        except Exception:
            logger.exception("get_dialogs не удался")

    # ------------------------------------------------------------ чаты
    async def entity(self, chat: Any):
        if not self.ready:
            raise UserBotError(f"юзербот не подключён: {self.reason}")
        ref: Any = int(chat) if str(chat).lstrip("-").isdigit() else str(chat)
        try:
            return await self.client.get_entity(ref)
        except ValueError:
            # ID ещё нет в кеше сессии — обновим список диалогов и попробуем снова
            try:
                await self.client.get_dialogs()
                return await self.client.get_entity(ref)
            except Exception as exc:
                raise UserBotError(
                    f"аккаунт юзербота не видит чат {chat} (он должен быть участником чата): {exc}"
                )
        except Exception as exc:
            raise UserBotError(f"не удалось открыть чат {chat}: {exc}")

    async def title(self, chat: Any) -> str:
        key = str(chat)
        if key.lstrip("-").isdigit() and int(key) in self._titles:
            return self._titles[int(key)]
        try:
            ent = await self.entity(chat)
            title = getattr(ent, "title", None) or getattr(ent, "first_name", None) or key
        except UserBotError:
            return key
        if key.lstrip("-").isdigit():
            self._titles[int(key)] = title
        return title

    # ------------------------------------------------------------ сканирование
    async def recent_people(
        self,
        chat: Any,
        *,
        mode: str,
        count: int,
        exclude: Set[int],
        scan_cap: int = 3000,
        max_people: int = 50,
    ) -> Dict[str, Any]:
        """Уникальные авторы последних сообщений чата (новые первыми).

        mode="msgs":   читаем последние `count` сообщений и берём людей, которые в них писали (не больше max_people).
        mode="people": набираем `count` последних людей (не из exclude), но не глубже scan_cap сообщений.
        """
        ent = await self.entity(chat)
        limit = count if mode == "msgs" else scan_cap

        people: List[Dict[str, Any]] = []
        seen: Set[int] = set()
        scanned = 0

        try:
            async for msg in self.client.iter_messages(ent, limit=limit):
                scanned += 1
                if getattr(msg, "action", None) is not None:      # служебные (вступил/вышел…)
                    continue
                uid = msg.sender_id
                if not uid or uid in seen:
                    continue
                seen.add(uid)

                sender = msg.sender
                if sender is None:
                    try:
                        sender = await msg.get_sender()
                    except Exception:
                        sender = None
                if not isinstance(sender, User) or sender.bot or sender.deleted:
                    continue
                if self.me is not None and sender.id == self.me.id:
                    continue
                if sender.id in exclude:
                    continue

                text = (msg.raw_text or "").strip().replace("\n", " ")
                people.append({
                    "id": sender.id,
                    "name": " ".join(p for p in (sender.first_name, sender.last_name) if p) or str(sender.id),
                    "username": sender.username or "",
                    "text": text[:120],
                    "ts": int(msg.date.timestamp()) if msg.date else 0,
                })
                if mode == "people" and len(people) >= count:
                    break
                if mode == "msgs" and len(people) >= max_people:
                    break
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек. (лимит запросов), попробуй позже")
        except UserBotError:
            raise
        except Exception as exc:
            logger.exception("Ошибка чтения истории %s", chat)
            raise UserBotError(f"не удалось прочитать историю: {type(exc).__name__}: {exc}")

        return {"people": people, "scanned": scanned}
