# -*- coding: utf-8 -*-
"""
Leads — выдача людей из чатов мафии, которым ещё не писали в личку.

Как работает:
  • Аккаунт-«юзербот» подключается прямо в боте: /userbot → «Подключить аккаунт»
    (бот сам спросит api_id/api_hash, номер, код и пароль 2FA). Аккаунт должен состоять в нужных чатах.
  • В настройках модуля (/cfg → Leads → Чаты) добавляются ID чатов.
  • /leads (в личке с ботом): выбираешь чат → «прочитать сообщения» (до 50 людей из них) или «найти людей» (до 10) →
    число. Бот читает историю чата юзерботом и выдаёт людей — каждого отдельным сообщением,
    не больше 10 за раз, с кнопками «✅ Написал» / «❌ Не написал».
  • «Написал» — человек скрывается из выдачи на N дней (по умолчанию 3) у всех админов.
  • /leadstats — статистика: кто пользуется выдачей, сколько людей выдано/написано, по каким чатам.
"""

import datetime
import logging
import re
import time
from typing import Any, Dict, List, Optional

from aiogram.exceptions import TelegramBadRequest
from core.botconfig import looks_like_command
import asyncio
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core import ConfigValue, Module, ModuleConfig, callback, command, utils, validators, watcher
from core.userbot import UserBot, UserBotError, credentials, qr_png

logger = logging.getLogger(__name__)

PFX = "ld"
DAY = 86400


def _btn(text: str, data: str = "", url: str = "") -> InlineKeyboardButton:
    if url:
        return InlineKeyboardButton(text=text[:60], url=url)
    return InlineKeyboardButton(text=text[:60], callback_data=data)


# Telegram не даёт ставить кнопку tg://user?id=… на человека, которого бот не знает
# (BUTTON_USER_INVALID), и на того, кто скрыл упоминания (BUTTON_USER_PRIVACY_RESTRICTED).
# В обоих случаях карточку надо отправить без кнопки «👤 По ID», иначе падает вся отправка.
_BUTTON_USER_ERRORS = ("BUTTON_USER_INVALID", "BUTTON_USER_PRIVACY_RESTRICTED")


def _user_button_error(exc: Exception) -> bool:
    """Ошибка именно из-за кнопки «По ID», а не из-за текста или разметки."""
    text = str(exc)
    return any(code in text for code in _BUTTON_USER_ERRORS)


def _kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


def _ts(ts: int) -> str:
    if not ts:
        return "—"
    return datetime.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


class LeadsMod(Module):
    """👥 Выдача людей из чатов (юзербот), кому ещё не писали"""

    name = "Leads"

    def __init__(self):
        V = validators
        self.config = ModuleConfig(
            ConfigValue(
                "chats",
                [],
                "💬 Чаты для выдачи — числовые ID чатов (например -1001234567890).\n"
                "Аккаунт юзербота должен состоять в этих чатах. Узнать ID: команда /curid в чате "
                "(если бот там есть) или @username_to_id_bot.",
                validator=V.IdSeries(),
            ),
            ConfigValue(
                "cooldown_days",
                3,
                "⏳ Сколько дней не показывать человека после «✅ Написал».",
                validator=V.Integer(minimum=0, maximum=365),
            ),
            ConfigValue(
                "skip_hours",
                0,
                "⏭ Сколько часов не показывать после «❌ Не написал» (0 — сразу может выдаться снова).",
                validator=V.Integer(minimum=0, maximum=24 * 30),
            ),
            ConfigValue(
                "empty_days",
                7,
                "🚫 На сколько дней скрывать человека после кнопки «Пустой человек» (не удалось написать).",
                validator=V.Integer(minimum=1, maximum=365),
            ),
            ConfigValue(
                "skip_admins",
                True,
                "🛡 Пропускать админов чатов (и админов бота) в выдаче.",
                validator=V.Boolean(),
            ),
            ConfigValue(
                "batch_size",
                10,
                "📨 Сколько людей выдавать за один раз (максимум 10).",
                validator=V.Integer(minimum=1, maximum=10),
            ),
            ConfigValue(
                "msg_options",
                "100,300,500",
                "💬 Варианты «прочитать сообщения» (числа через запятую). Из них выдаётся до 50 людей.",
                validator=V.String(),
            ),
            ConfigValue(
                "people_options",
                "5,10",
                "👥 Варианты «найти людей» (числа через запятую, максимум 10).",
                validator=V.String(),
            ),
            ConfigValue(
                "scan_cap",
                3000,
                "🔎 Максимум сообщений, которые читать в режиме «последние люди».",
                validator=V.Integer(minimum=100, maximum=20000),
            ),
        )
        self.ub: Optional[UserBot] = None
        self._sessions: Dict[int, Dict[str, Any]] = {}
        self._login: Dict[int, Dict[str, Any]] = {}
        self._qr_tasks: Dict[int, Any] = {}

    # ------------------------------------------------------------ жизненный цикл
    async def on_load(self):
        self.ub = UserBot(self.data_dir, self._creds)
        ok = await self.ub.start()
        if not ok:
            logger.warning("Leads: юзербот не подключён — %s", self.ub.reason)

    async def on_unload(self):
        if self.ub is not None:
            await self.ub.stop()

    def _creds(self):
        """api_id/api_hash: из .env, а если там нет — те, что ввели в боте."""
        env = credentials()
        if env:
            return env
        saved = self.db.get("creds")
        if saved and saved.get("id") and saved.get("hash"):
            return int(saved["id"]), str(saved["hash"])
        return None

    # ------------------------------------------------------------ данные
    def _opts(self, key: str, fallback: List[int], cap: int = 1000000) -> List[int]:
        nums = []
        for part in str(self.config[key]).replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0:
                nums.append(min(int(part), cap))
        return sorted(set(nums)) or fallback

    def _excluded(self) -> set:
        """ID людей, которых сейчас не показываем (написали недавно / пропустили недавно)."""
        now = time.time()
        written = self.db.get("written", {}) or {}
        skipped = self.db.get("skipped", {}) or {}
        empty = self.db.get("empty", {}) or {}
        cool = self.config["cooldown_days"] * DAY
        empty_ttl = self.config["empty_days"] * DAY
        keep_e = {k: v for k, v in empty.items() if now - v < empty_ttl}
        if len(keep_e) != len(empty):
            self.db.set("empty", keep_e)
        skip = self.config["skip_hours"] * 3600

        keep_w = {k: v for k, v in written.items() if now - v < max(cool, 0)}
        keep_s = {k: v for k, v in skipped.items() if now - v < max(skip, 0)}
        if len(keep_w) != len(written):
            self.db.set("written", keep_w)
        if len(keep_s) != len(skipped):
            self.db.set("skipped", keep_s)

        return {int(k) for k in keep_w} | {int(k) for k in keep_s} | {int(k) for k in keep_e}

    def _bump(self, user, chat_id: Optional[int], title: str = "", **inc: int) -> None:
        st = self.db.get("stats", None) or {"users": {}, "chats": {}}
        u = st["users"].setdefault(str(user.id), {
            "name": "", "username": "", "requests": 0, "issued": 0, "written": 0, "skipped": 0, "empty": 0,
        })
        u["name"], u["username"] = user.full_name, user.username or ""
        c = None
        if chat_id is not None:
            c = st["chats"].setdefault(str(chat_id), {
                "title": title, "requests": 0, "issued": 0, "written": 0, "skipped": 0, "empty": 0,
            })
            if title:
                c["title"] = title
        for key, value in inc.items():
            u[key] = u.get(key, 0) + value
            if c is not None:
                c[key] = c.get(key, 0) + value
        u["last"] = int(time.time())
        self.db.set("stats", st)

    # ------------------------------------------------------------ экраны
    async def _chat_menu(self):
        if self.ub is None or not self.ub.ready:
            reason = self.ub.reason if self.ub else "модуль не запущен"
            return (
                "⚠️ <b>Юзербот не подключён</b>\n"
                f"{utils.escape_html(reason)}\n\n"
                "Подключить аккаунт: /userbot (бот сам спросит данные и код входа).",
                _kb([_btn("🔑 Подключить аккаунт", f"{PFX}:li")]),
            )
        chats = self.config["chats"]
        if not chats:
            return (
                "📭 <b>Чаты не добавлены.</b>\n"
                "Админ: /cfg → 🧩 Leads → «Чаты для выдачи» → ➕ Добавить (числовой ID чата).",
                None,
            )
        rows = []
        for chat in chats:
            title = await self.ub.title(chat)
            rows.append([_btn(f"💬 {title}", f"{PFX}:m:{chat}")])
        return "📋 <b>Выбери чат</b>, из которого выдать людей:", InlineKeyboardMarkup(inline_keyboard=rows)

    async def _edit(self, call: CallbackQuery, text: str, kb: Optional[InlineKeyboardMarkup] = None):
        try:
            await call.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.warning("edit_text не удался: %s", exc)

    # ------------------------------------------------------------ команды
    @command("leads", aliases=("выдача",), doc="/leads — выдать людей из чатов, которым ещё не писали (в личке)")
    async def leadscmd(self, message):
        if message.chat.type != "private":
            await utils.answer(message, "ℹ️ Выдача работает в личке с ботом — напиши мне /leads там.")
            return
        text, kb = await self._chat_menu()
        await message.answer(text, reply_markup=kb)

    # ------------------------------------------------------------ поиск человека по юзу
    @staticmethod
    def _parse_ref(text: str) -> str:
        """@юзернейм, t.me/юзернейм или ID → строка для поиска; иначе пустая строка."""
        t = (text or "").strip()
        m = re.fullmatch(r"@([A-Za-z][A-Za-z0-9_]{3,31})", t) \
            or re.fullmatch(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?", t)
        if m:
            return "@" + m.group(1)
        m = re.fullmatch(r"(?:id\s*)?(\d{7,12})", t, flags=re.I)
        return m.group(1) if m else ""

    @command("find", aliases=("юз", "найти"), doc="/find @юзернейм — найти человека по всем чатам (где состоит, когда писал)")
    async def findcmd(self, message):
        if message.chat.type != "private":
            await utils.answer(message, "ℹ️ Поиск работает в личке с ботом.")
            return
        ref = self._parse_ref(utils.get_args_raw(message))
        if not ref:
            await utils.answer(message, "Пришли юзернейм: <code>/find @username</code>\n"
                                        "Или просто отправь мне <code>@username</code>, ссылку t.me/… или ID.")
            return
        await self._do_find(message, ref)

    async def _do_find(self, message, ref: str):
        if self.ub is None or not self.ub.ready:
            await message.answer("⚠️ Юзербот не подключён: /userbot", )
            return
        chats = self.config["chats"]
        if not chats:
            await message.answer("📭 Чаты не добавлены: /cfg → Leads → Чаты для выдачи.")
            return
        if self.ub.lock.locked():
            await message.answer("⏳ Юзербот сейчас занят другим поиском, повтори через минуту.")
            return

        status = await message.answer(f"🔎 Ищу <code>{utils.escape_html(ref)}</code> в чатах: 0/{len(chats)}…")
        last_edit = [0.0]

        async def progress(i: int, total: int, title: str):
            if time.time() - last_edit[0] < 1.0 and i != total:
                return
            last_edit[0] = time.time()
            try:
                await status.edit_text(
                    f"🔎 Ищу <code>{utils.escape_html(ref)}</code>\n"
                    f"Проверяю чат {i}/{total}: <b>{utils.escape_html(title)}</b>"
                )
            except Exception:
                pass

        async with self.ub.lock:
            try:
                res = await self.ub.find_user(ref, chats, progress)
            except UserBotError as exc:
                await status.edit_text(f"❌ {utils.escape_html(exc)}")
                return

        await self._show_find(status, res, message.from_user.id)

    async def _show_find(self, status, res: Dict[str, Any], req: int) -> None:
        """Показать карточку /find; если Telegram не даёт кнопку «По ID» — показать без неё."""
        text, kb = self._find_result(res, req)
        try:
            await status.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if not _user_button_error(exc):
                raise
            # человек незнаком боту / скрыл упоминания — повторяем без кнопки «По ID»
            text, kb = self._find_result(res, req, with_id_button=False)
            await status.edit_text(text, reply_markup=kb)

    def _find_result(self, res: Dict[str, Any], req: int, with_id_button: bool = True):
        esc = utils.escape_html
        pid = res["id"]
        now = time.time()
        in_chats = [r for r in res["results"] if r["state"] == "in"]
        total = len(res["results"])

        head = [f'👤 <a href="tg://user?id={pid}">{esc(res["name"])}</a>'
                + (f" · <code>@{esc(res['username'])}</code>" if res["username"] else ""),
                f"🆔 <code>{pid}</code>",
                f"📍 Состоит в <b>{len(in_chats)}</b> из {total} чатов"]

        marks = []
        for key, ttl, label in (
            ("written", self.config["cooldown_days"] * DAY, "✅ уже писали"),
            ("skipped", self.config["skip_hours"] * 3600, "❌ отмечен «не написал»"),
            ("empty", self.config["empty_days"] * DAY, "🚫 отмечен «пустой»"),
        ):
            ts = (self.db.get(key, {}) or {}).get(str(pid))
            if ts and now - ts < ttl:
                marks.append(f"{label} ({_ts(int(ts))})")
        if marks:
            head.append("🏷 " + ", ".join(marks))

        rows = []
        for r in sorted(res["results"], key=lambda r: {"in": 0, "unknown": 1, "out": 2}[r["state"]]):
            icon = {"in": "✅", "out": "➖", "unknown": "⚠️"}[r["state"]]
            line = f"{icon} <b>{esc(r['title'])}</b>"
            if r["state"] == "in":
                line += " · админ" if r["admin"] else ""
            elif r["state"] == "out":
                line += " · не состоит"
            else:
                line += " · не удалось проверить"
            if r["last"]:
                when = _ts(r["last"]["ts"])
                line += (f' · писал(а) <a href="{r["last"]["link"]}">{when}</a>' if r["last"]["link"]
                         else f" · писал(а) {when}")
            elif r["state"] != "unknown":
                line += " · сообщений нет"
            rows.append(line)

        text = "\n".join(head) + "\n\n" + utils.section("💬 <b>По чатам</b>", rows)
        text += ("\n\n<i>✅ Написал — скрою на %d дн.\n❌ Не написал — останется в выдаче\n"
                 "🚫 Пустой — не вышло написать, скрою на %d дн.</i>") % (
            self.config["cooldown_days"], self.config["empty_days"])

        btns = []
        if res["username"]:
            btns.append(_btn(f"💬 @{res['username']}", url=f"https://t.me/{res['username']}"))
        if with_id_button:
            btns.append(_btn("👤 По ID", url=f"tg://user?id={pid}"))
        kb = _kb(btns, [_btn("✅ Написал", f"{PFX}:w:{req}:{pid}"), _btn("❌ Не написал", f"{PFX}:n:{req}:{pid}")],
                 [_btn("🚫 Пустой человек", f"{PFX}:e:{req}:{pid}")])
        return text, kb

    @command("leadstats", doc="/leadstats — статистика выдачи людей")
    async def leadstatscmd(self, message):
        full = message.from_user.id in self.admin_ids
        await utils.answer(message, self._stats_html(full, message.from_user.id) or "Пока нет данных.")

    def stats_text(self) -> Optional[str]:
        return self._stats_html(True, 0)

    def _stats_html(self, full: bool, uid: int) -> Optional[str]:
        st = self.db.get("stats", None)
        if not st or not st.get("users"):
            return None
        esc = utils.escape_html

        if not full:
            me = st["users"].get(str(uid))
            if not me:
                return "📊 <b>Выдача людей</b>\nУ тебя пока нет запросов."
            return (
                "📊 <b>Твоя статистика выдачи</b>\n"
                f"Запросов: <b>{me['requests']}</b>, выдано людей: <b>{me['issued']}</b>, "
                f"написал: <b>{me['written']}</b>, не написал: <b>{me.get('skipped', 0)}</b>, пустых: <b>{me.get('empty', 0)}</b>"
            )

        users, chats = st["users"], st.get("chats", {})
        tot = {k: sum(u.get(k, 0) for u in users.values()) for k in ("requests", "issued", "written", "skipped", "empty")}
        out = [
            "📊 <b>Выдача людей (Leads)</b>\n"
            f"🔎 Запросов: <b>{tot['requests']}</b> · 📨 выдано: <b>{tot['issued']}</b>\n"
            f"✅ написали: <b>{tot['written']}</b> · ❌ не написали: <b>{tot['skipped']}</b> · 🚫 пустых: <b>{tot['empty']}</b>"
        ]
        top = sorted(users.items(), key=lambda kv: (kv[1]["requests"], kv[1]["issued"]), reverse=True)[:10]
        rows = []
        for i, (key, u) in enumerate(top, 1):
            uname = f" @{esc(u['username'])}" if u.get("username") else ""
            rows.append(
                f'{i}. <a href="tg://user?id={key}">{esc(u["name"] or key)}</a>{uname} — '
                f'🔎{u["requests"]} 📨{u["issued"]} ✅{u["written"]}'
            )
        out.append(utils.section("🏆 <b>Кто чаще пользуется</b> <i>(запросы · выдано · написал)</i>", rows))
        if chats:
            rows = [
                f'{esc(c.get("title") or key)} (<code>{key}</code>) — 🔎{c["requests"]} 📨{c["issued"]} ✅{c["written"]}'
                for key, c in sorted(chats.items(), key=lambda kv: kv[1]["issued"], reverse=True)
            ]
            out.append(utils.section("💬 <b>По чатам</b>", rows))
        return "\n\n".join(out)

    # ------------------------------------------------------------ кнопки
    @callback(PFX)
    async def on_button(self, call: CallbackQuery):
        if call.message is None:
            await call.answer()
            return
        parts = call.data.split(":")
        action = parts[1]
        uid = call.from_user.id

        if action == "c":                                   # к списку чатов
            text, kb = await self._chat_menu()
            await self._edit(call, text, kb)
            await call.answer()
            return

        if action == "m":                                   # выбор режима
            chat = parts[2]
            if chat not in self.config["chats"]:
                await call.answer("Чат больше не в списке", show_alert=True)
                return
            title = await self.ub.title(chat)
            await self._edit(
                call,
                f"💬 <b>{utils.escape_html(title)}</b>\nЧто смотреть?",
                _kb(
                    [_btn("💬 Прочитать сообщения", f"{PFX}:o:{chat}:m")],
                    [_btn("👥 Найти людей", f"{PFX}:o:{chat}:p")],
                    [_btn("◀️ К чатам", f"{PFX}:c")],
                ),
            )
            await call.answer()
            return

        if action == "o":                                   # выбор числа
            chat, mode = parts[2], parts[3]
            nums = (self._opts("msg_options", [100, 300, 500]) if mode == "m"
                    else self._opts("people_options", [5, 10], cap=10))
            what = "сообщений" if mode == "m" else "людей"
            row = [_btn(str(n), f"{PFX}:s:{chat}:{mode}:{n}") for n in nums]
            rows = [row[i:i + 3] for i in range(0, len(row), 3)]
            rows.append([_btn("◀️ Назад", f"{PFX}:m:{chat}")])
            await self._edit(
                call,
                ("Сколько последних <b>сообщений</b> прочитать?\n"
                 "Выдам людей, которые в них писали (не больше 50), кому ещё не писали."
                 if mode == "m" else
                 "Сколько <b>людей</b> найти? (максимум 10)\n"
                 "Найду последних активных, кому ещё не писали."),
                InlineKeyboardMarkup(inline_keyboard=rows),
            )
            await call.answer()
            return

        if action == "s":                                   # запуск сканирования
            await self._scan(call, parts[2], parts[3], min(int(parts[4]), 10) if parts[3] == "p" else int(parts[4]))
            return

        if action == "more":
            if int(parts[2]) != uid:
                await call.answer("Это не твоя выдача", show_alert=True)
                return
            await call.answer()
            try:
                await call.message.delete()
            except Exception:
                pass
            await self._send_batch(call.message.chat.id, call.from_user)
            return

        if action == "end":
            if int(parts[2]) != uid:
                await call.answer("Это не твоя выдача", show_alert=True)
                return
            self._sessions.pop(uid, None)
            await self._edit(call, "🏁 Выдача завершена. Новая — /leads")
            await call.answer()
            return

        if action in ("w", "n", "e"):                       # написал / не написал / пустой
            await self._mark(call, action, int(parts[2]), int(parts[3]))
            return

        if action in ("li", "lo", "lc", "lm"):                    # вход/выход/отмена входа в аккаунт
            await self._userbot_buttons(call, action)
            return

        await call.answer()

    # ------------------------------------------------------------ сканирование
    async def _scan(self, call: CallbackQuery, chat: str, mode: str, n: int):
        if self.ub is None or not self.ub.ready:
            await call.answer("Юзербот не подключён", show_alert=True)
            return
        if chat not in self.config["chats"]:
            await call.answer("Чат больше не в списке", show_alert=True)
            return
        if self.ub.lock.locked():
            await call.answer("⏳ Сейчас идёт другое сканирование, попробуй через минуту", show_alert=True)
            return

        await call.answer()
        await self._edit(call, "⏳ Читаю историю чата…")

        user = call.from_user
        title = await self.ub.title(chat)
        async with self.ub.lock:
            try:
                res = await self.ub.recent_people(
                    chat, mode="msgs" if mode == "m" else "people", count=n,
                    exclude=self._excluded(), scan_cap=self.config["scan_cap"], max_people=50,
                    skip_admins=self.config["skip_admins"],
                    skip_ids=set(self.admin_ids) if self.config["skip_admins"] else set(),
                )
            except UserBotError as exc:
                await self._edit(call, f"❌ {utils.escape_html(exc)}",
                                 _kb([_btn("◀️ К чатам", f"{PFX}:c")]))
                return

        people = res["people"]
        self._bump(user, int(chat), title, requests=1)

        if not people:
            await self._edit(
                call,
                f"🤷 В «{utils.escape_html(title)}» никого нового: просмотрено {res['scanned']} сообщений, "
                "все авторы уже отмечены или это боты.",
                _kb([_btn("◀️ К чатам", f"{PFX}:c")]),
            )
            return

        self._sessions[user.id] = {
            "people": people, "pos": 0, "chat": int(chat), "title": title, "total": len(people),
        }
        await self._edit(
            call,
            f"✅ <b>{utils.escape_html(title)}</b>: найдено <b>{len(people)}</b> чел. "
            f"(просмотрено сообщений: {res['scanned']}).",
        )
        await self._send_batch(call.message.chat.id, user)

    async def _send_batch(self, chat_id: int, user) -> None:
        sess = self._sessions.get(user.id)
        if not sess:
            await self.bot.send_message(chat_id, "Выдача устарела — начни заново: /leads")
            return

        size = self.config["batch_size"]
        batch = sess["people"][sess["pos"]:sess["pos"] + size]
        esc = utils.escape_html

        for p in batch:
            pid = p["id"]
            uname = f" · <code>@{esc(p['username'])}</code>" if p["username"] else ""
            cool, empty_d = self.config["cooldown_days"], self.config["empty_days"]
            skip_h = self.config["skip_hours"]
            text = "\n".join([
                f'👤 <a href="tg://user?id={pid}">{esc(p["name"])}</a>{uname}',
                f"🆔 <code>{pid}</code> · 💬 {esc(sess['title'])}",
                "",
                f"<i>✅ Написал — скрою на {cool} дн.\n"
                f"❌ Не написал — {'скрою на ' + str(skip_h) + ' ч.' if skip_h else 'останется в выдаче'}\n"
                f"🚫 Пустой — не вышло написать, скрою на {empty_d} дн.</i>",
            ])

            def build(with_id_button: bool):
                rows = []
                links = []
                if p["username"]:
                    links.append(_btn(f"💬 @{p['username']}", url=f"https://t.me/{p['username']}"))
                if with_id_button:
                    links.append(_btn("👤 По ID", url=f"tg://user?id={pid}"))
                if links:
                    rows.append(links)
                rows.append([
                    _btn("✅ Написал", f"{PFX}:w:{user.id}:{pid}"),
                    _btn("❌ Не написал", f"{PFX}:n:{user.id}:{pid}"),
                ])
                rows.append([_btn("🚫 Пустой человек", f"{PFX}:e:{user.id}:{pid}")])
                return InlineKeyboardMarkup(inline_keyboard=rows)

            try:
                try:
                    await self.bot.send_message(chat_id, text, reply_markup=build(True))
                except TelegramBadRequest as exc:
                    if not _user_button_error(exc):
                        raise
                    await self.bot.send_message(chat_id, text, reply_markup=build(False))
            except Exception:
                logger.exception("Не удалось отправить карточку %s", pid)

        sess["pos"] += len(batch)
        self._bump(user, sess["chat"], sess["title"], issued=len(batch))

        left = sess["total"] - sess["pos"]
        if left > 0:
            await self.bot.send_message(
                chat_id,
                f"Показано {sess['pos']} из {sess['total']}. Осталось: {left}.",
                reply_markup=_kb([
                    _btn(f"➡️ Ещё {min(size, left)}", f"{PFX}:more:{user.id}"),
                    _btn("🏁 Хватит", f"{PFX}:end:{user.id}"),
                ]),
            )
        else:
            await self.bot.send_message(chat_id, f"🏁 Это все: {sess['total']} чел. Новая выдача — /leads")
            self._sessions.pop(user.id, None)

    # ------------------------------------------------------------ отметки
    async def _mark(self, call: CallbackQuery, action: str, req: int, target: int):
        if call.from_user.id != req:
            await call.answer("Это чужая выдача — запроси свою: /leads", show_alert=True)
            return

        sess = self._sessions.get(req) or {}
        chat_id = sess.get("chat")
        title = sess.get("title", "")
        text = call.message.text or ""
        header = text.split("\n", 1)[0]

        if action == "w":
            written = self.db.get("written", {}) or {}
            already = str(target) in written
            written[str(target)] = int(time.time())
            self.db.set("written", written)
            if not already:
                self._bump(call.from_user, chat_id, title, written=1)
            days = self.config["cooldown_days"]
            note = f"✅ Написал — скрыт на {days} дн." if days else "✅ Написал"
        elif action == "e":
            empty = self.db.get("empty", {}) or {}
            empty[str(target)] = int(time.time())
            self.db.set("empty", empty)
            self._bump(call.from_user, chat_id, title, empty=1)
            note = f"🚫 Пустой человек — скрыт на {self.config['empty_days']} дн."
        else:
            skipped = self.db.get("skipped", {}) or {}
            skipped[str(target)] = int(time.time())
            self.db.set("skipped", skipped)
            self._bump(call.from_user, chat_id, title, skipped=1)
            hours = self.config["skip_hours"]
            note = "❌ Не написал" + (f" — скрыт на {hours} ч." if hours else " — останется в выдаче")

        try:
            await call.message.edit_text(f"{header}\n{note}", reply_markup=None, parse_mode=None)
        except TelegramBadRequest:
            pass
        await call.answer("Отмечено")

    # ------------------------------------------------------------ подключение аккаунта
    def _userbot_status(self):
        ub = self.ub
        if ub is not None and ub.ready:
            me = ub.me
            name = " ".join(x for x in (getattr(me, "first_name", ""), getattr(me, "last_name", "")) if x)
            text = (f"🤖 <b>Юзербот подключён</b>\n{utils.escape_html(name)} "
                    f"(<code>{me.id}</code>)")
            kb = _kb([_btn("🔁 Сменить аккаунт", f"{PFX}:li")], [_btn("🚪 Выйти из аккаунта", f"{PFX}:lo")])
        else:
            reason = ub.reason if ub else "модуль не запущен"
            text = f"🤖 <b>Юзербот не подключён</b>\n{utils.escape_html(reason)}"
            kb = _kb([_btn("🔑 Подключить аккаунт", f"{PFX}:li")])
        return text, kb

    @command("userbot", access="owner", doc="/userbot — подключить аккаунт для выдачи людей (в личке)")
    async def userbotcmd(self, message):
        if message.chat.type != "private":
            await utils.answer(message, "ℹ️ Подключение аккаунта — только в личке с ботом.")
            return
        text, kb = self._userbot_status()
        await message.answer(text, reply_markup=kb)

    async def _ask(self, message, text: str, *, cancel: bool = True):
        kb = _kb([_btn("✖ Отмена", f"{PFX}:lc")]) if cancel else None
        await message.answer(text, reply_markup=kb)

    async def _userbot_buttons(self, call: CallbackQuery, action: str):
        uid = call.from_user.id
        if uid not in self.admin_ids:
            await call.answer("⛔ Только для админов", show_alert=True)
            return
        if call.message.chat.type != "private":
            await call.answer("Это делается в личке с ботом", show_alert=True)
            return

        if action == "lc":
            self._login.pop(uid, None)
            self._cancel_qr(uid)
            text, kb = self._userbot_status()
            await self._edit(call, text, kb)
            await call.answer("Отменено")
            return

        if action == "lo":
            if self.ub is not None:
                await self.ub.logout()
            text, kb = self._userbot_status()
            await self._edit(call, "🚪 Вышли из аккаунта.\n\n" + text, kb)
            await call.answer()
            return

        if action == "lm":                                  # выбран способ входа
            await call.answer()
            self._cancel_qr(uid)
            if call.data.endswith(":qr"):
                self._login[uid] = {"step": "qr"}
                self._qr_tasks[uid] = asyncio.create_task(self._qr_flow(call.message, uid))
            else:
                self._login[uid] = {"step": "phone"}
                await self._ask(
                    call.message,
                    "📱 <b>Вход по коду</b>\n\nПришли номер телефона аккаунта в международном формате, "
                    "например <code>+79991234567</code>.",
                )
            return

        # li — начать вход
        await call.answer()
        if self._creds() is None:
            self._login[uid] = {"step": "api_id"}
            await self._ask(
                call.message,
                "🔑 <b>Подключение аккаунта</b>\n\n"
                "Сначала нужны данные приложения: зайди на https://my.telegram.org → API development tools "
                "и создай приложение. Пришли мне <b>api_id</b> (число).",
            )
        else:
            self._login[uid] = {"step": "method"}
            await self._ask_method(call.message)

    async def _ask_method(self, message):
        await message.answer(
            "🔑 <b>Как войти в аккаунт?</b>\n\n"
            "📱 <b>По коду</b> — номер телефона, код из Telegram (и пароль 2FA, если есть).\n"
            "📷 <b>По QR-коду</b> — я пришлю картинку, отсканируй её с другого устройства, где аккаунт уже открыт: "
            "Настройки → Устройства → Подключить устройство.",
            reply_markup=_kb(
                [_btn("📱 По коду", f"{PFX}:lm:code"), _btn("📷 По QR-коду", f"{PFX}:lm:qr")],
                [_btn("✖ Отмена", f"{PFX}:lc")],
            ),
        )

    def _cancel_qr(self, uid: int) -> None:
        task = self._qr_tasks.pop(uid, None)
        if task is not None and not task.done():
            task.cancel()

    async def _qr_flow(self, message, uid: int) -> None:
        """Шлёт QR, обновляет его, пока не отсканируют (до ~2 минут)."""
        old = None
        cancel_kb = _kb([_btn("✖ Отмена", f"{PFX}:lc")])
        try:
            if self.ub.client is None:
                await self.ub.open(self._creds())
            url = await self.ub.qr_start()
            for attempt in range(6):
                try:
                    photo = BufferedInputFile(qr_png(url), filename="login.png")
                    new = await message.answer_photo(
                        photo,
                        caption="📷 <b>Отсканируй QR</b> с другого устройства: Настройки → Устройства → "
                                "Подключить устройство.\nКод обновляется сам, жду до 2 минут.",
                        reply_markup=cancel_kb,
                    )
                except UserBotError as exc:        # нет пакета qrcode — покажем ссылку
                    new = await message.answer(f"❌ {utils.escape_html(exc)}")
                    self._login.pop(uid, None)
                    return
                if old is not None:
                    try:
                        await old.delete()
                    except Exception:
                        pass
                old = new

                result = await self.ub.qr_wait(25)
                if result == "ok":
                    await old.delete()
                    await self._login_done(message, uid)
                    return
                if result == "password":
                    await old.delete()
                    self._login[uid] = {"step": "password"}
                    await self._ask(message, "🔐 На аккаунте включена двухфакторная защита. Пришли <b>пароль</b> "
                                             "(сообщение с ним я удалю).")
                    return
                url = await self.ub.qr_refresh()

            if old is not None:
                await old.delete()
            self._login.pop(uid, None)
            await message.answer("⌛ QR не отсканировали. Попробуй снова: /userbot")
        except asyncio.CancelledError:
            if old is not None:
                try:
                    await old.delete()
                except Exception:
                    pass
        except UserBotError as exc:
            self._login.pop(uid, None)
            await message.answer(f"❌ {utils.escape_html(exc)}")
        except Exception:
            logger.exception("QR-вход упал")
            self._login.pop(uid, None)
            await message.answer("❌ Не получилось войти по QR, подробности в логах.")
        finally:
            self._qr_tasks.pop(uid, None)

    @watcher()
    async def on_login_input(self, message):
        user = message.from_user
        if user is None or message.chat.type != "private" or not message.text:
            return
        st = self._login.get(user.id)
        if st is None:
            # просто прислали @юзернейм / ссылку / ID — ищем по чатам
            ref = self._parse_ref(message.text)
            if ref and not looks_like_command(message.text):
                await self._do_find(message, ref)
            return
        if looks_like_command(message.text) or user.id not in self.admin_ids:
            return

        text = message.text.strip()
        step = st["step"]

        async def drop():
            try:
                await message.delete()          # коды и пароли в чате не оставляем
            except Exception:
                pass

        try:
            if step == "api_id":
                if not text.isdigit():
                    await message.reply("api_id — это число. Попробуй ещё раз.")
                    return
                st.update(step="api_hash", api_id=int(text))
                await self._ask(message, "Теперь пришли <b>api_hash</b> (длинная строка из букв и цифр).")

            elif step == "api_hash":
                await drop()
                if not re.fullmatch(r"[0-9a-fA-F]{32}", text):
                    await message.answer("api_hash — 32 символа (цифры и буквы a–f). Попробуй ещё раз.")
                    return
                creds = (st["api_id"], text)
                self.db.set("creds", {"id": creds[0], "hash": creds[1]})
                await self.ub.open(creds)       # создаём клиент (пока без входа)
                st["step"] = "method"
                await message.answer("✅ Данные приложения сохранены.")
                await self._ask_method(message)

            elif step == "phone":
                await drop()
                phone = "+" + re.sub(r"\D", "", text)
                if len(phone) < 8:
                    await message.answer("Не похоже на номер. Формат: <code>+79991234567</code>.")
                    return
                if self.ub.client is None:
                    await self.ub.open(self._creds())
                await self.ub.login_send_code(phone)
                st["step"] = "code"
                await self._ask(
                    message,
                    "📩 Telegram отправил код в приложение (чат «Telegram»).\n\n"
                    "Пришли его <b>с разделителями</b>, например <code>1-2-3-4-5</code>: если отправить цифры "
                    "слитно, Telegram может посчитать код скомпрометированным и отменить вход.",
                )

            elif step == "code":
                await drop()
                code = re.sub(r"\D", "", text)
                if not code:
                    await message.answer("Пришли цифры кода, например <code>1-2-3-4-5</code>.")
                    return
                result = await self.ub.login_code(code)
                if result == "password":
                    st["step"] = "password"
                    await self._ask(message, "🔐 На аккаунте включена двухфакторная защита. Пришли <b>пароль</b> "
                                             "(сообщение с ним я удалю).")
                else:
                    await self._login_done(message, user.id)

            elif step == "password":
                await drop()
                await self.ub.login_password(text)
                await self._login_done(message, user.id)

        except UserBotError as exc:
            msg = str(exc)
            if msg.startswith("EXPIRED:"):
                st["step"] = "phone"
                await self._ask(message, f"❌ {utils.escape_html(msg[8:])}. Пришли номер телефона ещё раз.")
            else:
                await self._ask(message, f"❌ {utils.escape_html(msg)}")

    async def _login_done(self, message, uid: int):
        self._login.pop(uid, None)
        text, kb = self._userbot_status()
        await message.answer("✅ <b>Аккаунт подключён!</b>\n\n" + text + "\n\nТеперь добавь чаты: /cfg → Leads → Чаты для выдачи, "
                             "и пользуйся /leads.", reply_markup=kb)
