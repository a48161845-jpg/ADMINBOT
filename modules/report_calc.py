# -*- coding: utf-8 -*-
"""
ReportCalc — подсчёт процентов по отчётам для Telegram-бота.

Как работает:
  • Участник присылает отчёт (в ЛС боту ИЛИ в разрешённую группу):
        24.11.26
        10 часов смен
        10 выдач
        5 приглашений (2 КП 3 ЗП)
        итог
  • Бот отвечает ДВУМЯ сообщениями:
      1) тот же отчёт, у каждой строки дописан её процент, в «итог» — сумма:
            24.11.26
            10 часов смен=350%
            10 выдач=20%
            5 приглашений (2 КП 3 ЗП)=80%
            итог=450%
      2) отдельным сообщением — подробный расчёт (что и как посчитано).
  • Любые красивые шрифты (𝐊𝐏, ＫＰ, ᴋᴘ, ⓚⓟ и т.п.) распознаются.
  • Выходные (сб/вс): всё ×2, кроме смен — у них своя ставка за час.
  • Донат: монеты 🪙 и евро 💶 (ставки в конфиге).
  • .%  /  /percent — справка.
  • /pcalc (ответом на отчёт или с текстом) — ручной подсчёт.
"""

import re
import time
import datetime
import logging
import unicodedata

from aiogram.exceptions import TelegramBadRequest
from aiogram.utils.text_decorations import html_decoration

from core import ConfigValue, Module, ModuleConfig, command, utils, validators, watcher

logger = logging.getLogger(__name__)

INF = 10 ** 9
MARK = "📊 Расчёт процентов"

# ---------------------------------------------------------------- шрифты

_SMALL_CAPS = {
    "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g",
    "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n",
    "ᴏ": "o", "ᴘ": "p", "ʀ": "r", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v",
    "ᴡ": "w", "ʏ": "y", "ᴢ": "z", "ᴨ": "п", "ᴦ": "г", "ᴫ": "л", "ᴎ": "и",
}
# латиница, похожая на кириллицу (для «КП» написанного латиницей и т.п.)
_LAT2CYR = str.maketrans({
    "a": "а", "c": "с", "e": "е", "h": "н", "k": "к", "m": "м",
    "o": "о", "p": "р", "t": "т", "x": "х", "y": "у", "ё": "е",
})

_NUM = r"(\d+(?:[.,]\d+)?)"
_SPECIAL_FLOOD_MODES = ("давай поженимся", "разведемся", "бункер")


def _norm(s):
    """Приводит любой «шрифт» к обычным строчным буквам. Переносы строк сохраняются."""
    s = unicodedata.normalize("NFKC", s or "")
    s = "".join(_SMALL_CAPS.get(c, c) for c in s)
    s = "".join(
        c for c in s
        if unicodedata.category(c) not in ("Mn", "Me", "Cf")
        and (unicodedata.category(c) != "Cc" or c.isspace())
    )
    return s.lower().translate(_LAT2CYR)


def _collapse(s):
    return re.sub(r"\s+", " ", s or "").strip()


def fmt(x):
    x = round(float(x), 2)
    return str(int(x)) if x == int(x) else str(x).rstrip("0").rstrip(".")


class ReportCalcMod(Module):
    """📊 Считает проценты по отчётам (ЛС и разрешённая группа)"""

    name = "ReportCalc"

    def __init__(self):
        V = validators
        self.config = ModuleConfig(
            # ───────── 👥 Доступ
            ConfigValue(
                "allowed_group",
                "",
                "👥 Разрешённая группа — ID или @username.\n"
                "Бот работает в ней самой и в ЛС только с её участниками "
                "(отчёты и справка .%). Пусто = отчёты принимаются только в личке от админов бота (ADMIN_IDS).",
                validator=V.String(),
            ),
            # ───────── 💎 Начисления
            ConfigValue(
                "rates",
                [
                    "КП|10|кп|1|1",
                    "ЗП|20|зп|1|1",
                    "СПП|40|спп|1|1",
                    "Режим|10|режим|1|1",
                    "Флуд режим|50|флуд режим,флуд|1|1",
                    "Рубрика в бук|0|рубрика в бук,рубрики в бук,рубрик в бук|1|1",
                    "Режим в бук|0|режим в бук,режимы в бук|1|1",
                    "Турнир|0|турнир|0|1",
                    "Актив|0|актив|0|1",
                    "Пропуск смены|-100|пропуск|0|0",
                ],
                "💎 Виды начислений (по одному в строке).\n"
                "Формат: Название | % за 1 шт | алиасы через запятую | бонус эмодзи (1/0) | х2 в выходные (1/0)\n"
                "Пример: КП|10|кп|1|1\n"
                "Отрицательный % = штраф.",
                validator=V.Series(),
            ),
            # ───────── 📦 Выдачи
            ConfigValue(
                "issue_aliases",
                "выдач,выдан,выдал",
                "📦 Выдачи — слова для поиска (через запятую).",
                validator=V.String(),
            ),
            ConfigValue(
                "issue_tiers",
                ["14=2", "30=4", "55=6", "inf=8"],
                "📦 Выдачи — % за каждую.\n"
                "Формат: до_скольки=процент. inf = и больше.\n"
                "Ставка выбирается по общему числу выдач за отчёт. В выходные х2.",
                validator=V.Series(),
            ),
            # ───────── ⏰ Смены
            ConfigValue(
                "hour_words",
                "ч,час,часа,часов",
                "⏰ Смены — слова, обозначающие часы (через запятую).",
                validator=V.String(),
            ),
            ConfigValue(
                "hour_tiers",
                ["2=20", "4=25", "6=30", "inf=35"],
                "⏰ Смены в будни — % за каждый час.\n"
                "Формат: до_скольки_часов=процент_за_час. inf = и больше.",
                validator=V.Series(),
            ),
            # ───────── 📅 Выходные
            ConfigValue(
                "weekend_hour_rate",
                40,
                "📅 Выходные (сб/вс) — % за час смены. Смены на х2 не умножаются.",
                validator=V.Float(),
            ),
            ConfigValue(
                "weekend_multiplier",
                2,
                "📅 Выходные — множитель для всего, кроме смен.",
                validator=V.Float(),
            ),
            ConfigValue(
                "weekend_words",
                "выходной,выходные,сб,вс,суббота,воскресенье",
                "📅 Выходные — слова в отчёте, означающие выходной "
                "(работают, только если даты в отчёте нет).",
                validator=V.String(),
            ),
            # ───────── 🎁 Донат
            ConfigValue(
                "coin_rate",
                150,
                "🪙 Донат монетами — % за 1 монету.",
                validator=V.Float(),
            ),
            ConfigValue(
                "coin_words",
                "монет,🪙",
                "🪙 Донат монетами — слова/эмодзи для поиска (через запятую). "
                "«монет» ловит: монета, монеты, монету…",
                validator=V.String(),
            ),
            ConfigValue(
                "euro_rate",
                30,
                "💶 Донат евро — сколько % даётся за каждые «euro_step» евро.",
                validator=V.Float(),
            ),
            ConfigValue(
                "euro_step",
                100,
                "💶 Донат евро — за сколько евро даётся «euro_rate» %. "
                "По умолчанию 100 евро = 30%.",
                validator=V.Float(),
            ),
            ConfigValue(
                "euro_words",
                "евро,💶,€",
                "💶 Донат евро — слова/эмодзи для поиска (через запятую).",
                validator=V.String(),
            ),
            ConfigValue(
                "donate_x2",
                False,
                "🎁 Донат — умножать на х2 в выходные?",
                validator=V.Boolean(),
            ),
            # ───────── ✨ Бонус эмодзи
            ConfigValue(
                "emoji_bonus",
                4,
                "✨ Бонус — +% за премиум эмодзи (к ставке за час и к видам с бонусом=1).",
                validator=V.Float(),
            ),
            ConfigValue(
                "emoji_pack",
                "bondage_mafia",
                "✨ Бонус — короткое имя пака премиум эмодзи (из ссылки t.me/addemoji/...). "
                "Пусто = бонус выключен.",
                validator=V.String(),
            ),
            # ───────── 🖋 Оформление ответа
            ConfigValue(
                "show_line_percent",
                True,
                "🖋 Дописывать % к каждой строке отчёта?",
                validator=V.Boolean(),
            ),
            ConfigValue(
                "line_format",
                "={}%",
                "🖋 Как дописывать % к строке. {} = значение.\n"
                "Пример: «={}%» → «10 выдач=20%», « — {}%» → «10 выдач — 20%».",
                validator=V.String(),
            ),
            ConfigValue(
                "show_breakdown",
                True,
                "🖋 Присылать вторым сообщением подробный расчёт?",
                validator=V.Boolean(),
            ),
            ConfigValue(
                "help_extra",
                "",
                "🖋 Дополнительный текст в конце справки .% (можно HTML).",
                validator=V.String(),
            ),
        )
        self._members = {}
        self._pack_ids = None
        self._pack_name = None
        self._gid_cache = (None, None)
        self._gid_fail = 0.0

    async def on_load(self):
        self._me = await self.bot.me()

    # ---------------------------------------------------------------- config

    def _words(self, key):
        return [w for w in (_norm(a).strip() for a in str(self.config[key]).split(",")) if w]

    def _items(self):
        items = []
        for row in self.config["rates"]:
            parts = [p.strip() for p in str(row).split("|")]
            if len(parts) < 3:
                continue
            try:
                rate = float(parts[1].replace(",", "."))
            except ValueError:
                continue
            aliases = []
            for a in parts[2].split(","):
                a = _norm(a).strip()
                if not a:
                    continue
                # «п» латиницей выглядит как n / р (КП → KP, KN)
                for v in (a, a.replace("п", "р"), a.replace("п", "n")):
                    if v not in aliases:
                        aliases.append(v)
            if not aliases:
                continue
            items.append({
                "name": parts[0],
                "rate": rate,
                "aliases": aliases,
                "bonus": (parts[3] != "0") if len(parts) > 3 else True,
                "x2": (parts[4] != "0") if len(parts) > 4 else True,
            })
        return items

    @staticmethod
    def _tiers(rows):
        res = []
        for row in rows:
            if "=" not in str(row):
                continue
            k, v = str(row).split("=", 1)
            k = k.strip().lower()
            try:
                limit = INF if k in ("inf", "∞", "+") else float(k.replace(",", "."))
                res.append((limit, float(v.strip().replace(",", "."))))
            except ValueError:
                continue
        return sorted(res)

    @staticmethod
    def _tier_rate(tiers, value):
        for limit, rate in tiers:
            if value <= limit:
                return rate
        return tiers[-1][1] if tiers else 0

    def _line_tpl(self):
        tpl = str(self.config["line_format"])
        return tpl if "{}" in tpl else "={}%"

    # ---------------------------------------------------------------- access

    @staticmethod
    def _chat_ref(group):
        group = str(group).strip()
        if group.lstrip("-").isdigit():
            return int(group)
        return group if group.startswith("@") else "@" + group

    async def _group_id(self):
        group = str(self.config["allowed_group"]).strip()
        if not group:
            return None
        if self._gid_cache[0] == group and self._gid_cache[1] is not None:
            return self._gid_cache[1]
        if time.time() - self._gid_fail < 60:      # не долбим API, если группа недоступна
            return None
        try:
            chat = await self.bot.get_chat(self._chat_ref(group))
            self._gid_cache = (group, chat.id)
            return chat.id
        except Exception as exc:
            self._gid_fail = time.time()
            logger.warning("allowed_group не найдена (бот добавлен в группу?): %s", exc)
            return None

    async def _is_member(self, user_id):
        if user_id in self.admin_ids:
            return True
        group = str(self.config["allowed_group"]).strip()
        if not group:
            return False
        cached = self._members.get(user_id)
        if cached and time.time() - cached[1] < 600:
            return cached[0]
        ok = False
        try:
            member = await self.bot.get_chat_member(self._chat_ref(group), user_id)
            ok = member.status in ("creator", "administrator", "member") or (
                member.status == "restricted" and bool(getattr(member, "is_member", False))
            )
        except Exception as exc:
            logger.debug("get_chat_member(%s) не удался: %s", user_id, exc)
        self._members[user_id] = (ok, time.time())
        return ok

    async def _has_emoji_bonus(self, user_id):
        """Стоит ли у пользователя премиум-эмодзи из нужного пака рядом с ником.

        Bot API отдаёт эмодзи-статус через getChat, но только тем, кто уже
        писал боту (нажал /start). Для остальных бонус не начисляется."""
        pack = str(self.config["emoji_pack"]).strip()
        if not pack or not user_id:
            return False
        pack = pack.rstrip("/").split("/")[-1]
        try:
            if self._pack_ids is None or self._pack_name != pack:
                sticker_set = await self.bot.get_sticker_set(pack)
                self._pack_ids = {
                    str(st.custom_emoji_id) for st in sticker_set.stickers if st.custom_emoji_id
                }
                self._pack_name = pack
            chat = await self.bot.get_chat(user_id)
            doc_id = getattr(chat, "emoji_status_custom_emoji_id", None)
            expires = getattr(chat, "emoji_status_expiration_date", None)
            if expires is not None:
                ts = expires.timestamp() if hasattr(expires, "timestamp") else float(expires)
                if ts < time.time():
                    return False
            return bool(doc_id and str(doc_id) in self._pack_ids)
        except Exception as exc:
            logger.debug("emoji bonus check failed for %s: %s", user_id, exc)
            return False

    # ---------------------------------------------------------------- parsing

    @staticmethod
    def _alias_re(aliases):
        aliases = sorted(aliases, key=len, reverse=True)
        return "|".join(re.escape(a).replace(r"\ ", r"\s+") for a in aliases)

    def _parse(self, text):
        items = self._items()
        issue_al = self._words("issue_aliases")
        hour_al = self._words("hour_words")
        week_al = self._words("weekend_words")

        nlines = [_norm(l) for l in (text or "").split("\n")]
        counts = {i["name"]: 0.0 for i in items}
        state = {"issues": 0.0, "hours": 0.0, "coins": 0.0, "euros": 0.0, "found": False}
        declared = None

        specs = []
        for it in items:
            for al in it["aliases"]:
                specs.append((al, "item", it))
        for al in issue_al:
            specs.append((al, "issue", None))
        specs.sort(key=lambda s: len(s[0]), reverse=True)

        hour_re = None
        if hour_al:
            hour_re = re.compile(
                r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(?:%s)(?!\w)" % self._alias_re(hour_al)
            )

        # донат: сначала все «число слово», потом «слово число» — чтобы
        # «1 монета 100 евро» не склеилось неправильно
        don_before, don_after = [], []
        for kind, words in (("coins", self._words("coin_words")), ("euros", self._words("euro_words"))):
            if not words:
                continue
            body = self._alias_re(words)
            don_before.append((kind, re.compile(
                r"(?<![\w.,])%s\s*(?:[хx×]\s*)?(?:%s)\w*" % (_NUM, body))))
            don_after.append((kind, re.compile(
                r"(?<!\w)(?:%s)\w*\s*[:=\-–—хx×]?\s*%s(?!\d|[.,]\d|\s*%%)" % (body, _NUM))))

        def new_rec():
            return {"items": {}, "issues": 0.0, "hours": 0.0, "coins": 0.0,
                    "euros": 0.0, "flood_special": 0.0, "hit": False,
                    "has_pct": False}

        def add(rec, kind, n, name=None, flood_special=False):
            if kind == "item":
                counts[name] += n
                rec["items"][name] = rec["items"].get(name, 0.0) + n
                if name == "Флуд режим" and flood_special:
                    rec["flood_special"] += n
            else:
                state[kind] += n
                rec[kind] += n
            rec["hit"] = state["found"] = True

        def blank(line, m):
            return line[: m.start()] + " " * (m.end() - m.start()) + line[m.end():]

        def has_special_flood(text):
            return bool(re.search(
                r"(?<!\w)(?:%s)(?!\w)" % "|".join(
                    re.escape(mode) for mode in _SPECIAL_FLOOD_MODES
                ),
                text,
            ))

        def parse_line(line, rec, special_flood=False):
            hit = False
            if hour_re:
                for m in list(hour_re.finditer(line)):
                    add(rec, "hours", float(m.group(1).replace(",", ".")))
                    hit = True
                    line = blank(line, m)
            for kind, rx in don_before + don_after:
                for m in list(rx.finditer(line)):
                    add(rec, kind, float(m.group(1).replace(",", ".")))
                    hit = True
                    line = blank(line, m)
            for al, kind, it in specs:
                body = re.escape(al).replace(r"\ ", r"\s+")
                before = re.compile(r"(?<![\w.,])(\d+)\s*(?:[хx×]\s*)?(?:%s)\w*" % body)
                after = re.compile(
                    r"(?<!\w)(?:%s)\w*\s*[:=\-–—хx×]?\s*(\d+)(?![\d.,]|\s*%%)" % body
                )
                for rx in (before, after):
                    for m in list(rx.finditer(line)):
                        n = float(m.group(1))
                        if kind == "item":
                            add(rec, "item", n, it["name"], special_flood)
                        else:
                            add(rec, "issues", n)
                        hit = True
                        line = blank(line, m)
            return hit

        per_line = {}
        for idx, nl in enumerate(nlines):
            if "итог" in re.sub(r"[\W_]+", "", nl):
                m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*%", nl)
                if m:
                    declared = float(m.group(1).replace(",", "."))
                continue
            s = nl.strip()
            has_pct = bool(re.search(r"\d\s*%\s*$", s))
            line = re.sub(r"[-–—:=]\s*\d+(?:[.,]\d+)?\s*%\s*$", "", s)
            paren = re.findall(r"\(([^)]*)\)", line)
            main = re.sub(r"\([^)]*\)", " ", line)
            rec = new_rec()
            special_flood = has_special_flood(nl)
            if not parse_line(main, rec, special_flood):
                for p in paren:
                    parse_line(p, rec, special_flood)
            if rec["hit"]:
                rec["has_pct"] = has_pct
                per_line[idx] = rec

        # выходной?
        weekend = False
        date_found = False
        ntext = "\n".join(nlines)
        today = datetime.date.today()
        dm = re.search(r"(?<![\d.])(\d{1,2})[./](\d{1,2})[./](\d{4}|\d{2})(?!\d)", ntext)
        d = mo = y = None
        if dm:
            d, mo, y = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        else:
            for nl in nlines:
                m = re.fullmatch(r"\W*(?:дата\W*)?(\d{1,2})[./](\d{1,2})\W*", nl)
                if m:
                    d, mo, y = int(m.group(1)), int(m.group(2)), today.year
                    break
        if d:
            if y < 100:
                y += 2000
            try:
                weekend = datetime.date(y, mo, d).weekday() >= 5
                date_found = True
            except ValueError:
                pass
        if not date_found and week_al:
            wrx = r"(?<!\w)(?:%s)(?!\w)" % "|".join(re.escape(w) for w in week_al)
            weekend = bool(re.search(wrx, ntext))

        return {
            "found": state["found"],
            "counts": counts,
            "issues": state["issues"],
            "hours": state["hours"],
            "coins": state["coins"],
            "euros": state["euros"],
            "weekend": weekend,
            "declared": declared,
            "lines": per_line,
            "flood_special": sum(rec["flood_special"] for rec in per_line.values()),
        }

    # ---------------------------------------------------------------- calc

    def _calc(self, text, bonus_on):
        """Возвращает {"total", "text" (подробный расчёт), "lines" {номер_строки: %}} или None."""
        p = self._parse(text)
        if not p["found"]:
            return None
        items = self._items()
        by_name = {it["name"]: it for it in items}
        weekend = p["weekend"]
        bonus = float(self.config["emoji_bonus"]) if bonus_on else 0.0
        mult = float(self.config["weekend_multiplier"]) if weekend else 1.0
        dmult = mult if self.config["donate_x2"] else 1.0

        issue_rate = self._tier_rate(self._tiers(self.config["issue_tiers"]), p["issues"])
        if weekend:
            hour_base, hour_label = float(self.config["weekend_hour_rate"]), "выходной, без х2"
        else:
            hour_base = self._tier_rate(self._tiers(self.config["hour_tiers"]), p["hours"])
            hour_label = "будни"
        hour_rate = hour_base + bonus

        coin_rate = float(self.config["coin_rate"])
        euro_step = float(self.config["euro_step"]) or 100.0
        euro_rate = float(self.config["euro_rate"]) / euro_step      # % за 1 евро

        def item_rate(it):
            return it["rate"] + (bonus if it["bonus"] and it["rate"] > 0 else 0)

        def value_of(rec):
            v = 0.0
            for name, n in rec["items"].items():
                it = by_name[name]
                if name == "Флуд режим":
                    special_n = min(n, rec["flood_special"])
                    regular_n = n - special_n
                    special_rate = 100 + (bonus if it["bonus"] else 0)
                    v += regular_n * item_rate(it) * (mult if it["x2"] else 1.0)
                    v += special_n * special_rate * (mult if it["x2"] else 1.0)
                else:
                    v += n * item_rate(it) * (mult if it["x2"] else 1.0)
            v += rec["issues"] * issue_rate * mult
            v += rec["hours"] * hour_rate
            v += rec["coins"] * coin_rate * dmult
            v += rec["euros"] * euro_rate * dmult
            return v

        def mtxt(applied):
            return " × %s" % fmt(mult) if (weekend and applied and mult != 1) else ""

        rows = []
        total = 0.0

        for it in items:
            n = p["counts"][it["name"]]
            if not n:
                continue
            rate = item_rate(it)
            if it["name"] == "Флуд режим":
                special_n = min(n, p["flood_special"])
                regular_n = n - special_n
                if regular_n:
                    val = regular_n * rate * (mult if it["x2"] else 1.0)
                    total += val
                    rows.append("• %s (обычный): %s × %s%%%s = <b>%s%%</b>" % (
                        utils.escape_html(it["name"]), fmt(regular_n), fmt(rate),
                        mtxt(it["x2"]), fmt(val)))
                if special_n:
                    special_rate = 100 + (bonus if it["bonus"] else 0)
                    val = special_n * special_rate * (mult if it["x2"] else 1.0)
                    total += val
                    rows.append("• %s (Давай поженимся / Разведёмся / Бункер): "
                                "%s × %s%%%s = <b>%s%%</b>" % (
                        utils.escape_html(it["name"]), fmt(special_n),
                        fmt(special_rate), mtxt(it["x2"]), fmt(val)))
            else:
                val = n * rate * (mult if it["x2"] else 1.0)
                total += val
                rows.append("• %s: %s × %s%%%s = <b>%s%%</b>" % (
                    utils.escape_html(it["name"]), fmt(n), fmt(rate),
                    mtxt(it["x2"]), fmt(val)))

        if p["issues"]:
            val = p["issues"] * issue_rate * mult
            total += val
            rows.append("• 📦 Выдачи: %s × %s%%%s = <b>%s%%</b>" % (
                fmt(p["issues"]), fmt(issue_rate), mtxt(True), fmt(val)))

        if p["hours"]:
            val = p["hours"] * hour_rate
            total += val
            rows.append("• ⏰ Смена (%s): %s ч × %s%% = <b>%s%%</b>" % (
                hour_label, fmt(p["hours"]), fmt(hour_rate), fmt(val)))

        if p["coins"]:
            val = p["coins"] * coin_rate * dmult
            total += val
            rows.append("• 🪙 Донат (монеты): %s × %s%%%s = <b>%s%%</b>" % (
                fmt(p["coins"]), fmt(coin_rate), mtxt(self.config["donate_x2"]), fmt(val)))

        if p["euros"]:
            val = p["euros"] * euro_rate * dmult
            total += val
            rows.append("• 💶 Донат (евро): %s € × %s%%%s = <b>%s%%</b>" % (
                fmt(p["euros"]), fmt(euro_rate), mtxt(self.config["donate_x2"]), fmt(val)))

        out = ["<b>%s</b>" % MARK,
               "📅 День: %s" % ("выходной" if weekend else "будний"),
               ""]
        out += rows
        out.append("")
        if bonus_on:
            out.append("✨ Бонус премиум эмодзи: +%s%% учтён" % fmt(bonus))
        out.append("💰 <b>Итого: %s%%</b>" % fmt(total))
        declared = p["declared"]
        if declared is not None and abs(declared - total) > 0.01:
            out.append("⚠️ В отчёте указано %s%%, по расчёту получилось %s%%" % (fmt(declared), fmt(total)))

        line_vals = {}
        for i, rec in p["lines"].items():
            if rec["has_pct"]:
                continue
            v = value_of(rec)
            if abs(v) > 1e-9:
                line_vals[i] = v

        return {"total": total, "text": "\n".join(out), "lines": line_vals}

    # ---------------------------------------------------------------- отчёт с процентами

    def _unparse(self, text, entities):
        try:
            return html_decoration.unparse(text, entities)
        except Exception:
            logger.exception("unparse failed")
            return utils.escape_html(text)

    @staticmethod
    def _insert(raw, ents, pos, ins, extend):
        """Вставляет ins в raw на позицию pos, сдвигая/расширяя форматирование (entities)."""
        pos16 = len(raw[:pos].encode("utf-16-le")) // 2
        ins16 = len(ins.encode("utf-16-le")) // 2
        basic = ("bold", "italic", "underline", "strikethrough", "spoiler", "code")
        new_ents = []
        for e in ents:
            o, l = e.offset, e.length
            update = {}
            if o >= pos16:
                update["offset"] = o + ins16
            elif extend and e.type != "custom_emoji":
                inside = o < pos16 < o + l
                at_end = (o + l == pos16) and e.type in basic
                if inside or at_end:
                    update["length"] = l + ins16
            new_ents.append(e.model_copy(update=update) if update else e)
        return raw[:pos] + ins + raw[pos:], new_ents

    def _report_html(self, raw, ents, line_vals, total):
        """
        Оригинал отчёта (формат сохраняется):
          • у строк с начислениями дописан их процент,
          • в строку «итог» подставлена сумма.
        Возвращает (html, новый_текст).
        """
        raw = raw or ""
        ents = list(ents or [])
        lines = raw.split("\n")
        tpl = self._line_tpl()
        value = "%s%%" % fmt(total)

        starts, acc = [], 0
        for l in lines:
            starts.append(acc)
            acc += len(l) + 1

        idx, fill = None, False
        for i, l in enumerate(lines):
            letters = re.sub(r"[\W_]+", "", _norm(l))
            if "итог" in letters:
                idx = i
                fill = letters.split("итог", 1)[1] == ""
                break

        ins_list = []  # (позиция, текст, расширять_форматирование, порядок при равной позиции)

        if self.config["show_line_percent"]:
            for i, v in line_vals.items():
                if i == idx or i >= len(lines):
                    continue
                s = lines[i].rstrip()
                if s:
                    ins_list.append((starts[i] + len(s), tpl.replace("{}", fmt(v)), True, 0))

        if idx is not None:
            if fill:
                s = lines[idx].rstrip()
                if s.endswith("="):
                    ins = value
                elif s and s[-1] in ":-–—":
                    ins = " " + value
                else:
                    ins = tpl.replace("{}", fmt(total))
                ins_list.append((starts[idx] + len(s), ins, True, 0))
            # если «итог» уже заполнен — не трогаем
        else:
            ins_list.append((len(raw.rstrip()), "\nИтог" + tpl.replace("{}", fmt(total)), False, 1))

        # вставляем с конца к началу, чтобы позиции не уезжали
        ins_list.sort(key=lambda t: (t[0], t[3]), reverse=True)
        for pos, ins, extend, _ in ins_list:
            raw, ents = self._insert(raw, ents, pos, ins, extend)

        return self._unparse(raw, ents), raw

    async def _reply_html(self, message, html, plain):
        try:
            return await message.reply(html, parse_mode="HTML")
        except TelegramBadRequest:
            logger.warning("Отчёт с форматированием не принят Telegram — отправляю простым текстом")
            return await message.reply(plain, parse_mode=None)

    async def _send_result(self, message, raw, ents, res):
        """Два сообщения: 1) отчёт с процентами, 2) подробный расчёт."""
        html, new_raw = self._report_html(raw, ents, res["lines"], res["total"])
        first = await self._reply_html(message, html, new_raw)
        if self.config["show_breakdown"]:
            await first.reply(res["text"], parse_mode="HTML")

    # ---------------------------------------------------------------- help

    def _help_text(self):
        r = ["📖 <b>Как считаются проценты</b>", ""]

        r.append("📝 <b>Что прислать</b>")
        r.append("Отчёт в ЛС или в группу. Пример:")
        sample = "24.11.26\n10 часов смен\n10 выдач\n5 приглашений (2 КП 3 ЗП)\nитог"
        r.append("<code>%s</code>" % utils.escape_html(sample))
        try:
            res = self._calc(sample, False)
            if res:
                _, shown = self._report_html(sample, [], res["lines"], res["total"])
                r.append("")
                r.append("Я отвечу двумя сообщениями. Первое — отчёт с процентами:")
                r.append("<code>%s</code>" % utils.escape_html(shown))
                r.append("Второе — подробный расчёт, что и как посчитано.")
        except Exception:
            logger.exception("help example failed")
        r.append("Шрифты и оформление не меняются, любые красивые шрифты понимаю.")
        r.append("")

        r.append("💎 <b>За единицу</b>")
        for it in self._items():
            tags = ""
            if it["bonus"] and it["rate"] > 0:
                tags += " +бонус"
            if not it["x2"]:
                tags += " (без х2)"
            rate = "%s%%" % fmt(it["rate"])
            if it["name"] == "Флуд режим":
                rate += " обычно; 100% за Давай поженимся / Разведёмся / Бункер"
            r.append("• %s — %s%s [%s]" % (
                utils.escape_html(it["name"]), rate, tags,
                utils.escape_html(", ".join(it["aliases"]))))
        r.append("")

        r.append("📦 <b>Выдачи</b> (ставка зависит от общего числа):")
        prev = 0
        for limit, rate in self._tiers(self.config["issue_tiers"]):
            rng = "%s+" % fmt(prev + 1) if limit >= INF else "%s–%s" % (fmt(prev + 1), fmt(limit))
            r.append("• %s — по %s%%" % (rng, fmt(rate)))
            prev = limit
        r.append("")

        r.append("⏰ <b>Смены в будни</b> (за каждый час):")
        prev = 0
        for limit, rate in self._tiers(self.config["hour_tiers"]):
            rng = "от %s ч" % fmt(prev + 1) if limit >= INF else "%s–%s ч" % (fmt(prev + 1), fmt(limit))
            r.append("• %s — по %s%%" % (rng, fmt(rate)))
            prev = limit
        r.append("")

        r.append("📅 <b>Выходные (сб/вс)</b>")
        r.append("Всё ×%s, кроме смен. Смена — по %s%% за час (без х2). "
                 "Выходной определяется по дате в отчёте (дд.мм.гг или дд.мм)."
                 % (fmt(self.config["weekend_multiplier"]), fmt(self.config["weekend_hour_rate"])))
        r.append("")

        step = float(self.config["euro_step"]) or 100.0
        r.append("🎁 <b>Донат</b>")
        r.append("Покупай монеты 🪙 / евро 💶 — это дополнительный заработок %:")
        r.append("• 1 монета 🪙 — <b>%s%%</b>" % fmt(self.config["coin_rate"]))
        r.append("• %s евро 💶 — <b>%s%%</b>" % (fmt(step), fmt(self.config["euro_rate"])))
        r.append("В отчёте пиши, например: <code>1 монета</code> или <code>100 евро</code> "
                 "(понимаю [%s] и [%s]). %s" % (
                     utils.escape_html(", ".join(self._words("coin_words"))),
                     utils.escape_html(", ".join(self._words("euro_words"))),
                     "В выходные х%s." % fmt(self.config["weekend_multiplier"])
                     if self.config["donate_x2"] else "В выходные не умножается."))

        pack = str(self.config["emoji_pack"]).strip()
        if pack:
            pack = pack.rstrip("/").split("/")[-1]
            r.append("")
            r.append("✨ <b>Бонус эмодзи</b>")
            r.append("+%s%% к ставке, если на момент подсчёта рядом с ником стоит премиум эмодзи "
                     "из пака <a href=\"https://t.me/addemoji/%s\">%s</a>. "
                     "Не идёт к донату, выдачам, турнирам и призам за актив."
                     % (fmt(self.config["emoji_bonus"]), pack, pack))

        extra = str(self.config["help_extra"]).strip()
        if extra:
            r.append("")
            r.append(extra)
        return "\n".join(r)

    # ---------------------------------------------------------------- handlers

    async def _context_ok(self, message):
        """Справку и ручной подсчёт можно в разрешённой группе и в личке участникам."""
        user = message.from_user
        if user is None:
            return False
        if message.chat.type == "private":
            return await self._is_member(user.id)
        gid = await self._group_id()
        return gid is not None and message.chat.id == gid

    @watcher()
    async def watch(self, message):
        text = utils.text_of(message)
        if not text or MARK in text:       # свои расчёты не обрабатываем (защита от цикла)
            return

        user = message.from_user
        if user is None or user.is_bot:
            return

        gid = await self._group_id()
        in_group = gid is not None and message.chat.id == gid
        is_pm = message.chat.type == "private"
        if not (in_group or is_pm):
            return

        # справка .%  (в Telegram у бота нельзя назвать команду «%», поэтому это текстовый триггер)
        stripped = text.strip()
        if stripped == ".%" or stripped.startswith(".% "):
            if in_group or await self._is_member(user.id):
                await message.reply(self._help_text(), parse_mode="HTML")
            return

        # отчёты
        if utils.is_command_text(text):
            return
        if not self._parse(text)["found"]:
            return
        if not in_group and not await self._is_member(user.id):
            return

        bonus_on = await self._has_emoji_bonus(user.id)
        res = self._calc(text, bonus_on)
        if not res:
            return
        await self._send_result(message, text, utils.entities_of(message), res)

    @command("percent", doc="/percent — 📖 как считаются проценты, ставки и формат отчёта (то же, что .%)")
    async def percentcmd(self, message):
        if not await self._context_ok(message):
            return
        await message.reply(self._help_text(), parse_mode="HTML")

    @command("pcalc", doc="/pcalc [ответом на отчёт или текст] — 🧮 посчитать проценты вручную")
    async def pcalc(self, message):
        if not await self._context_ok(message):
            return
        reply = message.reply_to_message
        if reply is not None and utils.text_of(reply):
            raw, ents = utils.text_of(reply), utils.entities_of(reply)
            uid = reply.from_user.id if reply.from_user else None
        else:
            raw, ents, uid = utils.get_args_raw(message), [], None
        if not raw:
            await utils.answer(
                message,
                "ℹ️ Ответь этой командой на отчёт или напиши отчёт после неё:\n"
                "<code>/pcalc 24.11.26\n10 выдач\nитог</code>",
            )
            return
        if uid is None and message.from_user:
            uid = message.from_user.id      # свой текст — бонус по автору команды
        bonus_on = await self._has_emoji_bonus(uid) if uid else False
        res = self._calc(raw, bonus_on)
        if not res:
            await utils.answer(message, "🤷 Не нашёл в отчёте ничего для подсчёта.")
            return
        await self._send_result(message, raw, ents, res)
