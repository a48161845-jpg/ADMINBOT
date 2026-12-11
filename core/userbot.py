"""Юзербот (обычный аккаунт Telegram через Telethon) — читает историю чатов.

Нужен для модуля «Leads»: Bot API не умеет читать историю группы, а аккаунт — умеет.

Подключение — прямо в боте: /userbot (api_id/api_hash с my.telegram.org, номер, код, пароль 2FA —
бот спрашивает всё сам и сохраняет сессию в data/). Либо через .env (TG_API_ID, TG_API_HASH)
и `python userbot_login.py`.
"""

import asyncio
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

try:  # Telethon необязателен: без него модуль «Leads» просто не работает
    from telethon import TelegramClient
    from telethon.errors import (
        ApiIdInvalidError, FloodWaitError, PasswordHashInvalidError, PhoneCodeExpiredError,
        PhoneCodeInvalidError, PhoneNumberBannedError, PhoneNumberInvalidError,
        SessionPasswordNeededError, UserNotParticipantError, UsernameInvalidError,
        UsernameNotOccupiedError,
    )
    from telethon.tl.types import Channel, ChannelParticipantsAdmins, User
    HAVE_TELETHON = True
except ImportError:  # pragma: no cover
    TelegramClient = None  # type: ignore[assignment]
    HAVE_TELETHON = False


class UserBotError(Exception):
    """Понятная пользователю ошибка (показывается в чате)."""


def qr_png(url: str) -> bytes:
    """Картинка QR-кода для входа."""
    try:
        import io
        import qrcode
    except ImportError:
        raise UserBotError("для QR-входа нужен пакет qrcode: pip install qrcode[pil]")
    img = qrcode.make(url, box_size=8, border=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def session_path(data_dir: Path) -> str:
    return os.environ.get("USERBOT_SESSION") or str(Path(data_dir) / "userbot")


def credentials() -> Optional[tuple]:
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if api_id.isdigit() and api_hash:
        return int(api_id), api_hash
    return None


class UserBot:
    def __init__(self, data_dir: Path, get_creds: Optional[Callable[[], Optional[tuple]]] = None):
        self.data_dir = Path(data_dir)
        self._get_creds = get_creds or credentials
        self.client: Any = None
        self.me: Any = None
        self.ready = False
        self.reason = "не запущен"
        self._titles: Dict[int, str] = {}
        self._admins: Dict[int, tuple] = {}
        self._phone = ""
        self._code_hash = ""
        self._qr: Any = None
        self.lock = asyncio.Lock()       # один сканирующий запрос за раз (бережём лимиты)

    # ------------------------------------------------------------ жизненный цикл
    async def start(self) -> bool:
        if not HAVE_TELETHON:
            self.reason = "не установлен Telethon (pip install telethon)"
            return False
        creds = self._get_creds()
        if creds is None:
            self.reason = "не заданы api_id и api_hash — подключи аккаунт командой /userbot"
            return False
        return await self.open(creds)

    async def open(self, creds: tuple) -> bool:
        """Создаёт клиент. Если аккаунт уже авторизован — готов к работе, иначе ждёт входа."""
        if not HAVE_TELETHON:
            self.reason = "не установлен Telethon (pip install telethon)"
            return False
        await self.stop()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(session_path(self.data_dir), creds[0], creds[1])
        try:
            await self.client.connect()
            if not await self.client.is_user_authorized():
                self.reason = "аккаунт не подключён — нажми «Подключить аккаунт» в /userbot"
                return False
            await self._finish()
        except Exception as exc:
            logger.exception("Не удалось подключить юзербота")
            self.reason = f"ошибка подключения: {type(exc).__name__}: {exc}"
            return False
        return True

    async def _finish(self) -> None:
        self.me = await self.client.get_me()
        self.ready, self.reason = True, "ok"
        logger.info("Юзербот подключён: %s (id %s)", getattr(self.me, "first_name", ""), self.me.id)
        asyncio.create_task(self._warm())

    async def stop(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.ready = False

    # ------------------------------------------------------------ вход в аккаунт (из бота)
    def _need_client(self) -> None:
        if self.client is None:
            raise UserBotError("сначала нужны api_id и api_hash")

    async def login_send_code(self, phone: str) -> None:
        self._need_client()
        try:
            sent = await self.client.send_code_request(phone)
        except PhoneNumberInvalidError:
            raise UserBotError("неверный номер телефона (формат: +79991234567)")
        except PhoneNumberBannedError:
            raise UserBotError("этот номер заблокирован в Telegram")
        except ApiIdInvalidError:
            raise UserBotError("api_id/api_hash не подходят — проверь на my.telegram.org")
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек.")
        self._phone, self._code_hash = phone, sent.phone_code_hash

    async def login_code(self, code: str) -> str:
        """Возвращает «ok» или «password» (нужен пароль двухфакторной защиты)."""
        self._need_client()
        try:
            await self.client.sign_in(phone=self._phone, code=code, phone_code_hash=self._code_hash)
        except SessionPasswordNeededError:
            return "password"
        except PhoneCodeInvalidError:
            raise UserBotError("неверный код, попробуй ещё раз")
        except PhoneCodeExpiredError:
            raise UserBotError("EXPIRED:код устарел — начни вход заново")
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек.")
        await self._finish()
        return "ok"

    async def login_password(self, password: str) -> None:
        self._need_client()
        try:
            await self.client.sign_in(password=password)
        except PasswordHashInvalidError:
            raise UserBotError("неверный пароль, попробуй ещё раз")
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек.")
        await self._finish()

    async def qr_start(self) -> str:
        """Начинает вход по QR-коду, возвращает ссылку tg://login?token=…"""
        self._need_client()
        self._qr = await self.client.qr_login()
        return self._qr.url

    async def qr_wait(self, timeout: float = 25) -> str:
        """«ok» — вошли, «password» — нужен пароль 2FA, «timeout» — QR устарел (нужен qr_refresh)."""
        try:
            await self._qr.wait(timeout)
        except asyncio.TimeoutError:
            return "timeout"
        except SessionPasswordNeededError:
            return "password"
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек.")
        await self._finish()
        return "ok"

    async def qr_refresh(self) -> str:
        await self._qr.recreate()
        return self._qr.url

    async def logout(self) -> None:
        if self.client is not None:
            try:
                await self.client.log_out()
            except Exception:
                logger.exception("log_out не удался")
        self.ready, self.me, self.reason = False, None, "аккаунт вышел — подключи заново: /userbot"
        self.client = None

    async def _warm(self) -> None:
        """Подгружаем диалоги, чтобы Telethon знал access_hash чатов по их ID."""
        try:
            await self.client.get_dialogs()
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
    async def chat_admin_ids(self, ent) -> Set[int]:
        cached = self._admins.get(ent.id)
        if cached and time.time() - cached[1] < 600:
            return cached[0]
        ids: Set[int] = set()
        try:
            async for u in self.client.iter_participants(ent, filter=ChannelParticipantsAdmins):
                ids.add(u.id)
        except Exception as exc:
            logger.warning("Не удалось получить админов чата %s: %s", getattr(ent, "title", ent.id), exc)
        self._admins[ent.id] = (ids, time.time())
        return ids

    @staticmethod
    def _msg_link(ent, mid: int) -> str:
        username = getattr(ent, "username", None)
        if username:
            return f"https://t.me/{username}/{mid}"
        if isinstance(ent, Channel):
            return f"https://t.me/c/{ent.id}/{mid}"
        return ""

    @staticmethod
    def _username_of(sender) -> str:
        if sender.username:
            return sender.username
        for u in getattr(sender, "usernames", None) or []:
            if getattr(u, "active", True) and getattr(u, "username", ""):
                return u.username
        return ""

    async def recent_people(
        self,
        chat: Any,
        *,
        mode: str,
        count: int,
        exclude: Set[int],
        scan_cap: int = 3000,
        max_people: int = 50,
        skip_admins: bool = True,
        skip_ids: Optional[Set[int]] = None,
    ) -> Dict[str, Any]:
        """Уникальные авторы последних сообщений чата (новые первыми).

        mode="msgs":   читаем последние `count` сообщений и берём людей, которые в них писали (не больше max_people).
        mode="people": набираем `count` последних людей (не из exclude), но не глубже scan_cap сообщений.
        Пропускаются: боты, удалённые/скам/фейк, сам юзербот, админы чата и skip_ids (админы бота).
        """
        ent = await self.entity(chat)
        limit = count if mode == "msgs" else scan_cap

        skip: Set[int] = set(exclude) | set(skip_ids or ())
        admins: Set[int] = set()
        if skip_admins:
            admins = await self.chat_admin_ids(ent)
            skip |= admins
        if self.me is not None:
            skip.add(self.me.id)

        people: List[Dict[str, Any]] = []
        seen: Set[int] = set()
        scanned = 0
        skipped_admins = 0

        try:
            async for msg in self.client.iter_messages(ent, limit=limit):
                scanned += 1
                if getattr(msg, "action", None) is not None:      # служебные (вступил/вышел…)
                    continue
                uid = msg.sender_id
                if not uid or uid in seen:
                    continue
                seen.add(uid)
                if uid in skip:
                    if uid in admins:
                        skipped_admins += 1
                    continue

                sender = msg.sender
                if sender is None:
                    try:
                        sender = await msg.get_sender()
                    except Exception:
                        sender = None
                if not isinstance(sender, User):
                    continue
                if sender.bot or sender.deleted or getattr(sender, "scam", False) or getattr(sender, "fake", False):
                    continue

                text = (msg.raw_text or "").strip().replace("\n", " ")
                if not text and msg.media:
                    text = "[медиа]"
                people.append({
                    "id": sender.id,
                    "name": " ".join(p for p in (sender.first_name, sender.last_name) if p) or str(sender.id),
                    "username": self._username_of(sender),
                    "text": text[:120],
                    "ts": int(msg.date.timestamp()) if msg.date else 0,
                    "link": self._msg_link(ent, msg.id),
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

        return {"people": people, "scanned": scanned, "skipped_admins": skipped_admins}

    # ------------------------------------------------------------ поиск человека по чатам
    async def find_user(self, ref: str, chats: List[Any], progress: Optional[Callable] = None) -> Dict[str, Any]:
        """Проверяет человека (@юзернейм или ID) по списку чатов: состоит ли и когда писал последний раз."""
        if not self.ready:
            raise UserBotError(f"юзербот не подключён: {self.reason}")
        target: Any = int(ref) if ref.lstrip("-").isdigit() else ref
        try:
            user = await self.client.get_entity(target)
        except (UsernameInvalidError, UsernameNotOccupiedError):
            raise UserBotError("такого юзернейма нет в Telegram")
        except FloodWaitError as exc:
            raise UserBotError(f"Telegram просит подождать {exc.seconds} сек.")
        except ValueError:
            raise UserBotError("не нашёл такого человека. По ID я могу найти только тех, кого аккаунт юзербота "
                               "уже видел — пришли @юзернейм")
        if not isinstance(user, User):
            raise UserBotError("это не пользователь (канал или группа)")

        results: List[Dict[str, Any]] = []
        for i, chat in enumerate(chats, 1):
            item: Dict[str, Any] = {"chat": str(chat), "title": str(chat), "state": "unknown", "admin": False, "last": None}
            try:
                ent = await self.entity(chat)
            except UserBotError:
                results.append(item)
                continue
            item["title"] = getattr(ent, "title", None) or str(chat)
            if progress is not None:
                await progress(i, len(chats), item["title"])

            try:
                try:
                    perms = await self.client.get_permissions(ent, user)
                    item["state"] = "in"
                    item["admin"] = bool(getattr(perms, "is_admin", False))
                except UserNotParticipantError:
                    item["state"] = "out"
                except FloodWaitError:
                    raise
                except Exception:
                    item["state"] = "unknown"

                try:
                    async for msg in self.client.iter_messages(ent, from_user=user, limit=1):
                        item["last"] = {
                            "ts": int(msg.date.timestamp()) if msg.date else 0,
                            "link": self._msg_link(ent, msg.id),
                        }
                except FloodWaitError:
                    raise
                except Exception:
                    pass
            except FloodWaitError as exc:
                raise UserBotError(f"Telegram просит подождать {exc.seconds} сек. (лимит запросов), попробуй позже")

            results.append(item)
            await asyncio.sleep(0.3)

        return {
            "id": user.id,
            "name": " ".join(x for x in (user.first_name, user.last_name) if x) or str(user.id),
            "username": self._username_of(user),
            "results": results,
        }
