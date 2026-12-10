# -*- coding: utf-8 -*-
"""
Leads — выдача людей из чатов мафии, которым ещё не писали в личку.

Как работает:
  • В .env задаются TG_API_ID / TG_API_HASH. Владелец бота подключает аккаунт через QR-код
    в /leads; при включённой 2FA используется локальный `python userbot_login.py`.
    Аккаунт должен состоять в нужных чатах.
  • В настройках модуля (/cfg → Leads → Чаты) добавляются ID чатов.
  • /leads (в личке с ботом): выбираешь чат → «прочитать сообщения» (до 50 людей из них) или «найти людей» (до 10) →
    число. Бот читает историю чата юзерботом и выдаёт людей — каждого отдельным сообщением,
    не больше 10 за раз, с кнопками «✅ Написал» / «❌ Не написал».
  • «Написал» — человек скрывается из выдачи на N дней (по умолчанию 3) у всех админов.
  • /leadstats — статистика: кто пользуется выдачей, сколько людей выдано/написано, по каким чатам.
"""

import datetime
import io
import logging
import time
from typing import Any, Dict, List, Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core import ConfigValue, Module, ModuleConfig, callback, command, utils, validators
from core.userbot import UserBot, UserBotError

logger = logging.getLogger(__name__)

PFX = "ld"
DAY = 86400


def _btn(text: str, data: str = "", url: str = "") -> InlineKeyboardButton:
    if url:
        return InlineKeyboardButton(text=text[:60], url=url)
    return InlineKeyboardButton(text=text[:60], callback_data=data)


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

    # ------------------------------------------------------------ жизненный цикл
    async def on_load(self):
        self.ub = UserBot(self.data_dir)
        ok = await self.ub.start()
        if not ok:
            logger.warning("Leads: юзербот не подключён — %s", self.ub.reason)

    async def on_unload(self):
        if self.ub is not None:
            await self.ub.stop()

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
        cool = self.config["cooldown_days"] * DAY
        skip = self.config["skip_hours"] * 3600

        keep_w = {k: v for k, v in written.items() if now - v < max(cool, 0)}
        keep_s = {k: v for k, v in skipped.items() if now - v < max(skip, 0)}
        if len(keep_w) != len(written):
            self.db.set("written", keep_w)
        if len(keep_s) != len(skipped):
            self.db.set("skipped", keep_s)

        return {int(k) for k in keep_w} | {int(k) for k in keep_s}

    def _bump(self, user, chat_id: Optional[int], title: str = "", **inc: int) -> None:
        st = self.db.get("stats", None) or {"users": {}, "chats": {}}
        u = st["users"].setdefault(str(user.id), {
            "name": "", "username": "", "requests": 0, "issued": 0, "written": 0, "skipped": 0,
        })
        u["name"], u["username"] = user.full_name, user.username or ""
        c = None
        if chat_id is not None:
            c = st["chats"].setdefault(str(chat_id), {
                "title": title, "requests": 0, "issued": 0, "written": 0, "skipped": 0,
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
    async def _chat_menu(self, uid: Optional[int] = None):
        if self.ub is None or not self.ub.ready:
            reason = self.ub.reason if self.ub else "модуль не запущен"
            kb = None
            if uid in self.admin_ids:
                kb = _kb([_btn("👤 Подключить аккаунт по QR", f"{PFX}:qr")])
            return (
                "⚠️ <b>Аккаунт Telegram не подключён</b>\n"
                f"{utils.escape_html(reason)}\n\n"
                "Владелец бота может подключить аккаунт кнопкой ниже. Для QR-входа нужны "
                "<code>TG_API_ID</code> и <code>TG_API_HASH</code> в .env.",
                kb,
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

    async def _edit_caption(self, call: CallbackQuery, text: str, kb: Optional[InlineKeyboardMarkup] = None):
        try:
            await call.message.edit_caption(caption=text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.warning("edit_caption не удался: %s", exc)

    # ------------------------------------------------------------ команды
    @command("leads", aliases=("выдача",), doc="/leads — выдать людей из чатов, которым ещё не писали (в личке)")
    async def leadscmd(self, message):
        if message.chat.type != "private":
            await utils.answer(message, "ℹ️ Выдача работает в личке с ботом — напиши мне /leads там.")
            return
        text, kb = await self._chat_menu(message.from_user.id)
        await message.answer(text, reply_markup=kb)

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
                f"написал: <b>{me['written']}</b>, не написал: <b>{me.get('skipped', 0)}</b>"
            )

        users, chats = st["users"], st.get("chats", {})
        tot = {k: sum(u.get(k, 0) for u in users.values()) for k in ("requests", "issued", "written", "skipped")}
        out = [
            "📊 <b>Выдача людей (Leads)</b>",
            f"Запросов: <b>{tot['requests']}</b>, выдано: <b>{tot['issued']}</b>, "
            f"написали: <b>{tot['written']}</b>, не написали: <b>{tot['skipped']}</b>",
            "",
            "🏆 <b>Кто чаще всего пользуется</b> (запросы / выдано / написал):",
        ]
        top = sorted(users.items(), key=lambda kv: (kv[1]["requests"], kv[1]["issued"]), reverse=True)[:10]
        for i, (key, u) in enumerate(top, 1):
            uname = f" @{esc(u['username'])}" if u.get("username") else ""
            out.append(
                f'{i}. <a href="tg://user?id={key}">{esc(u["name"] or key)}</a>{uname} — '
                f'{u["requests"]} / {u["issued"]} / {u["written"]}'
            )
        if chats:
            out += ["", "💬 <b>По чатам</b> (запросы / выдано / написали):"]
            for key, c in sorted(chats.items(), key=lambda kv: kv[1]["issued"], reverse=True):
                out.append(f'• {esc(c.get("title") or key)} (<code>{key}</code>) — '
                           f'{c["requests"]} / {c["issued"]} / {c["written"]}')
        return "\n".join(out)

    # ------------------------------------------------------------ кнопки
    @callback(PFX)
    async def on_button(self, call: CallbackQuery):
        if call.message is None:
            await call.answer()
            return
        parts = call.data.split(":")
        action = parts[1]
        uid = call.from_user.id

        if action in ("qr", "qr_check", "qr_refresh", "qr_cancel"):
            if uid not in self.admin_ids:
                await call.answer("Подключать аккаунт может только владелец бота.", show_alert=True)
                return
            if call.message.chat.type != "private":
                await call.answer("Подключение доступно только в личке с ботом.", show_alert=True)
                return
            if self.ub is None:
                await call.answer("Модуль ещё не запущен.", show_alert=True)
                return

            if action == "qr_cancel":
                await self.ub.cancel_qr_login()
                await self._edit_caption(call, "Подключение отменено. Открой /leads, чтобы начать заново.")
                await call.answer("Отменено")
                return

            if action == "qr_check":
                try:
                    connected = await self.ub.check_qr_login()
                except UserBotError as exc:
                    await self._edit_caption(call, f"⚠️ {utils.escape_html(str(exc))}",
                                             _kb([_btn("🔄 Начать заново", f"{PFX}:qr")]))
                    await call.answer("Не удалось завершить вход", show_alert=True)
                    return
                if connected:
                    me = self.ub.me
                    name = utils.escape_html(getattr(me, "first_name", "Аккаунт"))
                    await self._edit_caption(call, f"✅ Аккаунт подключён: <b>{name}</b> (ID <code>{me.id}</code>).\nТеперь можно использовать /leads.")
                    await call.answer("Аккаунт подключён")
                else:
                    await call.answer("Пока не подтверждено. Отсканируй QR в Telegram и нажми ещё раз.", show_alert=True)
                return

            try:
                qr_url = await self.ub.begin_qr_login()
                if not qr_url:
                    me = self.ub.me
                    await self._edit(call, f"✅ Аккаунт уже подключён: <b>{utils.escape_html(getattr(me, 'first_name', 'Аккаунт'))}</b> (ID <code>{me.id}</code>).")
                    await call.answer("Уже подключён")
                    return
                import qrcode
                image = qrcode.make(qr_url)
                stream = io.BytesIO()
                image.save(stream, format="PNG")
                photo = BufferedInputFile(stream.getvalue(), filename="telegram_login_qr.png")
                await call.message.answer_photo(
                    photo,
                    caption=("👤 <b>Подключение Telegram</b>\n\n"
                             "1. Открой Telegram на устройстве, где уже выполнен вход.\n"
                             "2. Настройки → Устройства → Подключить устройство.\n"
                             "3. Отсканируй QR-код и подтверди вход.\n\n"
                             "⚠️ QR-код даёт этому серверу доступ к аккаунту. Сканируй его только "
                             "если доверяешь серверу. Никому не пересылай QR-код."),
                    reply_markup=_kb(
                        [_btn("🔄 Проверить подключение", f"{PFX}:qr_check")],
                        [_btn("♻️ Новый QR-код", f"{PFX}:qr_refresh")],
                        [_btn("❌ Отмена", f"{PFX}:qr_cancel")],
                    ),
                )
                await call.answer("QR-код отправлен")
            except UserBotError as exc:
                await self._edit(call, f"❌ {utils.escape_html(str(exc))}")
                await call.answer("Ошибка", show_alert=True)
            except ImportError:
                await self._edit(call, "❌ Не установлен пакет qrcode. Выполни: <code>pip install qrcode[pil]</code>")
                await call.answer("Нет зависимости qrcode", show_alert=True)
            except Exception as exc:
                logger.exception("Ошибка создания QR-входа")
                await self._edit(call, f"❌ Ошибка QR-входа: {utils.escape_html(type(exc).__name__)}")
                await call.answer("Ошибка QR-входа", show_alert=True)
            return

        if action == "c":                                   # к списку чатов
            text, kb = await self._chat_menu(uid)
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

        if action in ("w", "n"):                            # написал / не написал
            await self._mark(call, action, int(parts[2]), int(parts[3]))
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
            link = f'<a href="tg://user?id={p["id"]}">{esc(p["name"])}</a>'
            uname = f" · @{esc(p['username'])}" if p["username"] else ""
            lines = [
                f"👤 {link}{uname}",
                f"💬 Чат: <b>{esc(sess['title'])}</b> (<code>{sess['chat']}</code>)",
                f"🕒 Писал(а): {_ts(p['ts'])}",
            ]
            if p["text"]:
                lines.append(f"«{esc(p['text'])}»")
            rows = []
            if p["username"]:
                rows.append([_btn("💬 Открыть профиль", url=f"https://t.me/{p['username']}")])
            rows.append([
                _btn("✅ Написал", f"{PFX}:w:{user.id}:{p['id']}"),
                _btn("❌ Не написал", f"{PFX}:n:{user.id}:{p['id']}"),
            ])
            try:
                await self.bot.send_message(chat_id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            except Exception:
                logger.exception("Не удалось отправить карточку %s", p["id"])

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
