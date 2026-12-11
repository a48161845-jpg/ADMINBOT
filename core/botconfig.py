"""Общие настройки бота, проверка доступа и реестр пользователей.

• BotConfig.config — общий конфиг (редактируется через /cfg → «Бот»).
• AccessGate — middleware: бот работает только у главного админа, админов
  и участников «member_groups». Остальным он молчит (в ЛС — отвечает отказом).
• Реестр пользователей — кто писал боту в ЛС (нужен рассылке) и статистика
  использования команд.
• Реестр чатов — все группы/каналы, где бот что-то получил (нужен рассылке).
"""

import logging
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, TelegramObject, User

from . import validators as V
from .config import ConfigValue, ModuleConfig
from .storage import Storage

logger = logging.getLogger(__name__)

NAMESPACE = "__bot__"
_USERS = "users"
_CMDS = "cmd_usage"
_CHATS = "chats"

_LOOKS_LIKE_COMMAND = re.compile(r"^\s*[/.](?:[^\W\d_]|%)")


def looks_like_command(text: str) -> bool:
    """«/cur», «.cur», «.%», «.рассылка» — похоже на команду (в отличие от «.5 евро»)."""
    return bool(_LOOKS_LIKE_COMMAND.match(text or ""))


def command_name(text: str) -> str:
    token = (text or "").strip().split(None, 1)[0] if (text or "").strip() else ""
    return token[1:].split("@", 1)[0].lower()


def _chat_ref(value: str):
    value = str(value).strip()
    if value.lstrip("-").isdigit():
        return int(value)
    return value if value.startswith("@") else "@" + value


class BotConfig:
    def __init__(self, storage: Storage, env_admins: List[int], admin_ids: Set[int]):
        self.db = storage.namespace(NAMESPACE)
        self.env_admins = list(env_admins)
        self.main_admin: Optional[int] = self.env_admins[0] if self.env_admins else None
        self.admin_ids = admin_ids                 # живой набор, его же видят модули
        self._members: Dict[int, tuple] = {}
        self._deny_sent: Dict[int, float] = {}

        self.config = ModuleConfig(
            ConfigValue(
                "member_groups",
                [],
                "👥 Группы доступа — ID или @username.\n"
                "Бот работает только у участников этих групп (и у админов). "
                "Бот должен быть добавлен в группу. Пусто = доступ только у админов.",
                validator=V.IdSeries(),
            ),
            ConfigValue(
                "admins",
                [],
                "👑 Админы бота — числовые Telegram ID (дополнительно к ADMIN_IDS из .env).\n"
                "Главный админ — первый в ADMIN_IDS, его убрать нельзя. "
                "Менять этот список может только главный админ.",
                validator=V.IdSeries(numeric_only=True),
                main_only=True,
            ),
            ConfigValue(
                "deny_text",
                "⛔ Бот доступен только участникам рабочей группы.",
                "🚫 Что отвечать в ЛС тем, у кого нет доступа.",
                validator=V.String(),
            ),
            ConfigValue(
                "track_usage",
                True,
                "📈 Вести статистику использования команд (для /stats)?",
                validator=V.Boolean(),
            ),
        )
        self.config.bind(self.db, "Bot")
        self.config.on_change = self._on_change
        self.refresh_admins()

    # ------------------------------------------------------------------ админы
    def _on_change(self, key: str) -> None:
        if key == "admins":
            self.refresh_admins()
        elif key == "member_groups":
            self._members.clear()

    def refresh_admins(self) -> None:
        ids = set(self.env_admins)
        for raw in self.config["admins"]:
            try:
                ids.add(int(raw))
            except ValueError:
                pass
        self.admin_ids.clear()
        self.admin_ids.update(ids)

    def is_main(self, user_id: int) -> bool:
        return self.main_admin is not None and user_id == self.main_admin

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids

    # ------------------------------------------------------------- членство
    async def is_member(self, bot: Bot, user_id: int) -> bool:
        groups = self.config["member_groups"]
        if not groups:
            return False
        cached = self._members.get(user_id)
        if cached and time.time() - cached[1] < 600:
            return cached[0]

        ok = False
        for group in groups:
            try:
                member = await bot.get_chat_member(_chat_ref(group), user_id)
            except Exception as exc:
                logger.debug("get_chat_member(%s, %s) не удался: %s", group, user_id, exc)
                continue
            if member.status in ("creator", "administrator", "member") or (
                member.status == "restricted" and bool(getattr(member, "is_member", False))
            ):
                ok = True
                break
        self._members[user_id] = (ok, time.time())
        return ok

    async def allowed(self, bot: Bot, user_id: int) -> bool:
        return self.is_admin(user_id) or await self.is_member(bot, user_id)

    # --------------------------------------------------------------- реестр
    def users(self) -> Dict[str, Dict[str, Any]]:
        return self.db.get(_USERS, {}) or {}

    def register_user(self, user: User, *, private: bool, count_use: bool = False) -> None:
        users = self.users()
        key = str(user.id)
        now = int(time.time())
        rec = users.get(key)
        changed = False

        if rec is None:
            rec = {"first": now, "uses": 0, "pm": False, "blocked": False}
            users[key] = rec
            changed = True

        name = user.full_name
        if rec.get("name") != name or rec.get("username") != user.username:
            rec["name"], rec["username"] = name, user.username
            changed = True
        if private and (not rec.get("pm") or rec.get("blocked")):
            rec["pm"], rec["blocked"] = True, False
            changed = True
        if count_use:
            rec["uses"] = rec.get("uses", 0) + 1
            rec["last"] = now
            changed = True
        elif now - rec.get("last", 0) > 3600:
            rec["last"] = now
            changed = True

        if changed:
            self.db.set(_USERS, users)

    def mark_blocked(self, user_id: int) -> None:
        users = self.users()
        rec = users.get(str(user_id))
        if rec is not None and not rec.get("blocked"):
            rec["blocked"] = True
            self.db.set(_USERS, users)

    # ---------------------------------------------------------- реестр чатов
    def chats(self) -> Dict[str, Dict[str, Any]]:
        """Все группы/каналы, где бот что-то получал: id → {type, title, username, last}."""
        return self.db.get(_CHATS, {}) or {}

    def register_chat(self, chat) -> None:
        """Запоминает чат (для рассылки). Личку не трогаем — там реестр пользователей."""
        if chat is None or getattr(chat, "type", None) == "private":
            return
        chats = self.chats()
        key = str(chat.id)
        rec = dict(chats.get(key) or {})
        now = int(time.time())
        title = getattr(chat, "title", None) or getattr(chat, "full_name", None) or ""
        username = getattr(chat, "username", None)
        changed = False
        if not rec:
            changed = True
        if (rec.get("title"), rec.get("username"), rec.get("type")) != (title, username, chat.type):
            rec["title"], rec["username"], rec["type"] = title, username, chat.type
            changed = True
        if now - int(rec.get("last") or 0) > 3600:      # не пишем на диск на каждое сообщение
            rec["last"] = now
            changed = True
        if changed:
            chats[key] = rec
            self.db.set(_CHATS, chats)

    def forget_chat(self, chat_id: int) -> None:
        chats = self.chats()
        if chats.pop(str(chat_id), None) is not None:
            self.db.set(_CHATS, chats)

    def rename_chat(self, old_id: int, new_id: int) -> None:
        """Группа стала супергруппой — Telegram сменил ID."""
        chats = self.chats()
        rec = chats.pop(str(old_id), None)
        if rec is not None:
            chats[str(new_id)] = rec
            self.db.set(_CHATS, chats)

    async def seed_chats(self, bot: Bot) -> None:
        """Добавляет в реестр группы доступа: бот точно в них состоит."""
        for group in self.config["member_groups"]:
            try:
                chat = await bot.get_chat(_chat_ref(str(group)))
            except Exception as exc:
                logger.debug("seed_chats: %s недоступен (%s)", group, exc)
                continue
            self.register_chat(chat)

    def chat_title(self, chat_id) -> str:
        rec = self.chats().get(str(chat_id)) or {}
        return rec.get("title") or rec.get("username") or str(chat_id)

    def count_command(self, name: str) -> None:
        if not name:
            return
        cmds = self.db.get(_CMDS, {}) or {}
        cmds[name] = cmds.get(name, 0) + 1
        self.db.set(_CMDS, cmds)

    def command_usage(self) -> Dict[str, int]:
        return self.db.get(_CMDS, {}) or {}

    def should_notify_denied(self, user_id: int) -> bool:
        """Не спамим отказом: не чаще раза в минуту на человека."""
        now = time.time()
        if now - self._deny_sent.get(user_id, 0) < 60:
            return False
        self._deny_sent[user_id] = now
        return True


class AccessGate(BaseMiddleware):
    """Пропускает только админов и участников групп доступа.

    Сообщения без команд в группах не проверяются (они идут только в watcher'ы
    модулей, у которых свои списки чатов) — иначе пришлось бы дёргать API на каждое сообщение."""

    def __init__(self, cfg: BotConfig):
        self.cfg = cfg

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        bot: Bot = data["bot"]
        user = getattr(event, "from_user", None)

        if isinstance(event, Message):
            # группы и каналы запоминаем для рассылки (личка — в реестре пользователей)
            if event.chat.type != "private":
                self.cfg.register_chat(event.chat)

            if user is None or user.is_bot:
                return await handler(event, data)

            text = event.text or event.caption or ""
            private = event.chat.type == "private"
            is_cmd = looks_like_command(text)

            if not private and not is_cmd:
                return await handler(event, data)

            if is_cmd and not private:
                # команда другого бота («/start@other_bot») — не наша забота
                first = text.strip().split(None, 1)[0]
                if "@" in first:
                    me = await bot.me()
                    if first.split("@", 1)[1].lower() != (me.username or "").lower():
                        return await handler(event, data)

            if not await self.cfg.allowed(bot, user.id):
                if private and self.cfg.should_notify_denied(user.id):
                    try:
                        await event.answer(self.cfg.config["deny_text"], parse_mode=None)
                    except Exception:
                        pass
                return None

            if private:
                self.cfg.register_user(user, private=True, count_use=is_cmd)
            elif is_cmd:
                self.cfg.register_user(user, private=False, count_use=True)

            if is_cmd and self.cfg.config["track_usage"]:
                self.cfg.count_command(command_name(text))

            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            if user is None or await self.cfg.allowed(bot, user.id):
                return await handler(event, data)
            await event.answer("⛔ Нет доступа", show_alert=True)
            return None

        return await handler(event, data)


def build_chat_router(cfg: BotConfig) -> Router:
    """Служебный роутер: помнит, в каких группах/каналах бот состоит.

    • my_chat_member — бота добавили/выгнали (работает и для каналов);
    • migrate_to_chat_id — группа стала супергруппой (Telegram сменил ID).
    """

    router = Router(name="chat-registry")

    @router.my_chat_member()
    async def on_my_chat_member(event: ChatMemberUpdated) -> None:
        chat = event.chat
        if chat.type == "private":
            return
        status = getattr(event.new_chat_member, "status", "")
        if status in ("member", "administrator", "creator"):
            cfg.register_chat(chat)
        elif status in ("left", "kicked"):
            cfg.forget_chat(chat.id)

    @router.message(F.migrate_to_chat_id)
    async def on_migrate(event: Message) -> None:
        if event.migrate_to_chat_id:
            cfg.rename_chat(event.chat.id, event.migrate_to_chat_id)

    return router
