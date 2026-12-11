# -*- coding: utf-8 -*-
"""
ReportCalc — подсчёт процентов по отчётам для Telegram-бота.

Как работает (только по команде, на обычные сообщения бот НЕ реагирует):
  • Участник присылает отчёт (в ЛС боту ИЛИ в одну из разрешённых групп):
        24.11.26
        10 часов смен
        10 выдач
        5 приглашений (2 КП 3 ЗП)
        итог
  • Админ отвечает на отчёт командой  .%  (или /pcalc) — бот считает проценты
    и отвечает на сам отчёт ДВУМЯ сообщениями:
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
  • .%  — только подсчёт (ответом на отчёт). Справка — отдельной командой /percent.
  • Разрешённые группы — настройка «allowed_chats» (можно несколько), общий доступ
    по участникам группы доступа настраивается в общих настройках бота.
"""

import re
import time
import datetime
import logging
import unicodedata

from aiogram.exceptions import TelegramBadRequest
from aiogram.utils.text_decorations import html_decoration

from core import ConfigValue, Module, ModuleConfig, command, utils, validators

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

# ── распознавание времени. Всё, что нашли, превращается в часы (дробные — можно)
_RANGE_HHMM = re.compile(                     # 10:00-20:00, 10.00–20.30, 22:00 до 6:00
    r"(?<![\d:.,])(\d{1,2})[:.](\d{2})\s*(?:-|–|—|до|по)\s*(\d{1,2})[:.](\d{2})(?![\d:])"
)
_RANGE_WORDS = re.compile(                    # с 10 до 20, с 10:00 до 20:30, с 10 вечера до 6 утра
    r"(?<!\w)с(?:о)?\s+(\d{1,2})(?:[:.](\d{2}))?\s*(утра|вечера|дня|ночи)?\s*"
    r"(?:до|по)\s+(\d{1,2})(?:[:.](\d{2}))?\s*(утра|вечера|дня|ночи)?(?!\d)"
)
_BARE_RANGE = re.compile(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})")   # строка целиком: «10-20»
_HOURS_MIN = re.compile(r"(?<![\w.,])(\d{1,2})\s*ч\s*(\d{1,2})\s*м(?!\w)")   # 10ч30м
_MINUTES = re.compile(r"(?<![\w.,])(\d{1,3})\s*мин(?:ут\w{0,3})?(?!\w)")     # 30 минут
_SHIFTS = re.compile(                         # 2 смены по 5 часов
    r"(?<![\w.,])(\d+)\s*смен\w*\s*(?:по|х|×|\*)\s*(\d+(?:[.,]\d+)?)\s*(?:час\w{0,3}|ч)(?!\w)"
)
_HALF_HOUR = re.compile(r"(?<!\w)(полтора\s+час\w{0,3}|полчаса|пол\s+часа)(?!\w)")
_HOUR_LABEL = re.compile(r"(?:часы|часов|часа|ч|смены|смен)[:.]?")           # «Часы:» на отдельной строке


def _period_hour(h, period):
    """«10 вечера» → 22, «6 утра» → 6."""
    if period and h < 12 and period.startswith(("веч", "ноч")):
        return h + 12
    return h


_RANGE_TAIL = ("выходн", "будн", "работал", "смен", "час", "ч", "минут",
               "утра", "вечера", "дня", "ночи")


def _range_tail_ok(word):
    """После «10-20» может стоять только время/день, но не название начисления."""
    w = (word or "").lower()
    return any(w.startswith(t) for t in _RANGE_TAIL)


def _bare_range_hours(h1, h2):
    """«10-20» без «с/до»: считаем сменой только правдоподобный диапазон."""
    if not (4 <= h1 <= 23 and 0 <= h2 <= 23):
        return 0.0
    return _range_hours(h1, 0, h2, 0)


def _find_time_ranges(line, looks_like_count=None):
    """Все диапазоны времени в строке: [(match, часы), ...].

    Одна функция и для подсчёта, и для проверки «это та же смена, просто
    продублирована в скобках» — чтобы разбор и проверка не расходились."""
    found = []
    for m in _RANGE_HHMM.finditer(line):
        h1, m1, h2, m2 = (int(g) if g else 0 for g in m.groups())
        hours = _range_hours(h1, m1, h2, m2)
        if hours:
            found.append((m, hours))
    for m in _RANGE_WORDS.finditer(line):
        tok = re.match(r"[^\W\d_]+", line[m.end():].lstrip())
        if tok and looks_like_count and looks_like_count(tok.group(0)):
            continue                                  # «с 1 до 3 зп» — не время
        h1 = _period_hour(int(m.group(1)), m.group(3))
        h2 = _period_hour(int(m.group(4)), m.group(6))
        hours = _range_hours(h1, int(m.group(2) or 0), h2, int(m.group(5) or 0))
        if hours:
            found.append((m, hours))
    for m in _BARE_RANGE.finditer(line):
        tail = line[m.end():].strip(" \t\r\n.,;:!?()[]«»\"'")
        word = re.match(r"[^\W\d_]+", tail)
        if word and not _range_tail_ok(word.group(0)):
            continue                                  # «5-10 красных» — не время
        hours = _bare_range_hours(int(m.group(1)), int(m.group(2)))
        if hours:
            found.append((m, hours))
    return found


def _plain_hours(text):
    """«10 часов», «1,5ч», «Часы: 10», «10» — часы без диапазона. None, если не часы."""
    s = (text or "").strip()
    s = re.sub(r"^(?:часы|часов|часа|ч|смены|смен)\s*[:=\-–—]?\s*", "", s, flags=re.I)
    m = re.fullmatch(r"(\d+)\s*ч\s*(\d{1,2})\s*м\.?", s)                     # 10ч30м
    if m:
        return int(m.group(1)) + int(m.group(2)) / 60.0
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:час\w{0,3}|ч)\.?\s*"
                     r"(\d{1,2})\s*мин\w{0,3}\.?", s)                        # 8 часов 30 минут
    if m:
        return float(m.group(1).replace(",", ".")) + int(m.group(2)) / 60.0
    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:час\w{0,3}|ч)\.?", s)          # 10 часов
    if m:
        return float(m.group(1).replace(",", "."))
    if re.fullmatch(r"\d+(?:[.,]\d+)?", s):                                  # просто число
        return float(s.replace(",", "."))
    return None


def _only_hours(text):
    """Если в скобках только время (без начислений) — вернуть его часы, иначе None."""
    p = (text or "").strip()
    plain = _plain_hours(p)
    if plain is not None:
        return plain
    ranges = _find_time_ranges(p)
    if not ranges:
        return None
    chars = list(p)
    for m, _ in ranges:
        for i in range(m.start(), m.end()):
            chars[i] = " "
    leftover = "".join(chars).strip(" \t.,;:!?()[]«»\"'-–—")
    if leftover:
        return None                                                        # есть ещё что-то — не только время
    return sum(h for _, h in ranges)


def _range_hours(h1, m1, h2, m2):
    """Часы между двумя моментами; ночная смена (22:00–06:00) считается через полночь."""
    start = h1 * 60 + (m1 or 0)
    end = h2 * 60 + (m2 or 0)
    if not (0 <= h1 <= 24 and 0 <= h2 <= 24) or end == start:
        return 0.0
    if end < start:
        end += 24 * 60
    diff = (end - start) / 60.0
    return diff if 0 < diff <= 24 else 0.0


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
                "allowed_chats",
                [],
                "👥 Разрешённые чаты — ID или @username (можно несколько).\n"
                "В этих группах работает подсчёт (.% ответом на отчёт). В личке бот считает для "
                "админов и участников группы доступа (общие настройки бота). "
                "Бот должен быть добавлен в чат.",
                validator=V.IdSeries(),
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
                "✨ Бонус — +% за премиум эмодзи (к ставке за час и к видам с бонусом=1).\n"
                "Прибавляется после умножения на х2 и сам в выходные не удваивается.",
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
                "🖋 Дополнительный текст в конце справки /percent (можно HTML).",
                validator=V.String(),
            ),
        )
        self._pack_ids = None
        self._pack_name = None
        self._chat_cache = {}          # «@username» → (chat_id, время)

    async def on_load(self):
        self._me = await self.bot.me()
        self._migrate_old_config()

    def _migrate_old_config(self):
        """Раньше была одна «allowed_group» — переносим её в список allowed_chats."""
        stored = self.db.get("__config__", {}) or {}
        old = str(stored.get("allowed_group", "")).strip()
        if old and "allowed_chats" not in stored:
            try:
                self.config["allowed_chats"] = [old]
                logger.info("ReportCalc: allowed_group «%s» перенесена в allowed_chats", old)
            except Exception:
                logger.exception("не удалось перенести allowed_group")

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

    async def _allowed_ids(self):
        """ID всех разрешённых чатов (@username разрешается через API и кешируется)."""
        ids = set()
        for entry in self.config["allowed_chats"]:
            entry = str(entry).strip()
            if entry.lstrip("-").isdigit():
                ids.add(int(entry))
                continue
            cached = self._chat_cache.get(entry)
            if cached and (cached[0] is not None or time.time() - cached[1] < 60):
                if cached[0] is not None:
                    ids.add(cached[0])
                continue
            try:
                chat = await self.bot.get_chat(entry)
                self._chat_cache[entry] = (chat.id, time.time())
                ids.add(chat.id)
            except Exception as exc:        # не долбим API, если чат недоступен
                self._chat_cache[entry] = (None, time.time())
                logger.warning("allowed_chats: чат %s не найден (бот добавлен в чат?): %s", entry, exc)
        return ids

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
    def _alias_body(alias):
        """Регулярка одного алиаса.

        У длинных слов («выдач», «монет», «часов») разрешаем падежные окончания,
        у коротких («кп», «зп», «ч») — только целое слово: иначе «5 красных»
        засчитывалось как 5 КП (вариант «кр» от латинского «KP»)."""
        alias = str(alias)
        body = r"\s+".join(re.escape(p) for p in alias.split())
        return body + r"\w{0,3}" if len(alias) >= 3 else body + r"(?!\w)"

    @classmethod
    def _alias_re(cls, aliases):
        aliases = sorted(aliases, key=len, reverse=True)
        return "|".join(cls._alias_body(a) for a in aliases)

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

        # слова-начисления: нужны, чтобы «с 1 до 3 зп» не считалось сменой 1–3 часа
        count_words = set()
        for al in [a for it in items for a in it["aliases"]] + issue_al:
            for part in str(al).lower().split():
                if len(part) >= 2:
                    count_words.add(part)

        def looks_like_count(word):
            w = (word or "").lower()
            return any(w == c or (len(c) >= 3 and w.startswith(c)) for c in count_words)

        hour_re = hour_after = None
        if hour_al:
            hour_body = self._alias_re(hour_al)
            # «10 часов», «1,5 ч»
            hour_re = re.compile(
                r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(?:%s)" % hour_body
            )
            # «Часы: 10», «часов — 8» (слово, потом число)
            hour_after = re.compile(
                r"(?<!\w)(?:%s)\s*[:=\-–—хx×]?\s*(\d+(?:[.,]\d+)?)(?!\d|[.,]\d|\s*%%)" % hour_body
            )
            # «Смены: 10» — в этих отчётах «смены» и есть часы
            shift_label = re.compile(
                r"(?<!\w)смен\w*\s*[:=\-–—]?\s*(\d+(?:[.,]\d+)?)(?!\d|[.,]\d|\s*%%)"
            )
        else:
            shift_label = None

        # донат: сначала все «число слово», потом «слово число» — чтобы
        # «1 монета 100 евро» не склеилось неправильно
        don_before, don_after = [], []
        for kind, words in (("coins", self._words("coin_words")), ("euros", self._words("euro_words"))):
            if not words:
                continue
            body = self._alias_re(words)
            don_before.append((kind, re.compile(
                r"(?<![\w.,])%s\s*(?:[хx×]\s*)?(?:%s)" % (_NUM, body))))
            don_after.append((kind, re.compile(
                r"(?<!\w)(?:%s)\s*[:=\-–—хx×]?\s*%s(?!\d|[.,]\d|\s*%%)" % (body, _NUM))))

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

        def parse_time(line, rec):
            """Время в любом виде → часы. Возвращает строку с замазанными находками."""
            covered = []
            for m, hours in _find_time_ranges(line, looks_like_count):
                if any(m.start() < end and m.end() > start for start, end in covered):
                    continue                          # пересекающиеся диапазоны не суммируем
                covered.append((m.start(), m.end()))
                add(rec, "hours", hours)
                line = blank(line, m)
            for m in list(_HOURS_MIN.finditer(line)):          # 10ч30м
                add(rec, "hours", int(m.group(1)) + int(m.group(2)) / 60.0)
                line = blank(line, m)
            for m in list(_SHIFTS.finditer(line)):            # 2 смены по 5 часов
                add(rec, "hours", int(m.group(1)) * float(m.group(2).replace(",", ".")))
                line = blank(line, m)
            for m in list(_HALF_HOUR.finditer(line)):
                add(rec, "hours", 1.5 if m.group(1).startswith("полтора") else 0.5)
                line = blank(line, m)
            for m in list(_MINUTES.finditer(line)):           # 30 минут → 0.5 ч
                add(rec, "hours", int(m.group(1)) / 60.0)
                line = blank(line, m)
            return line

        def parse_line(line, rec, special_flood=False):
            hit = False
            line = parse_time(line, rec)
            if hour_re:
                for m in list(hour_re.finditer(line)):
                    add(rec, "hours", float(m.group(1).replace(",", ".")))
                    hit = True
                    line = blank(line, m)
                for m in list(hour_after.finditer(line)):
                    add(rec, "hours", float(m.group(1).replace(",", ".")))
                    hit = True
                    line = blank(line, m)
                if shift_label:
                    for m in list(shift_label.finditer(line)):
                        add(rec, "hours", float(m.group(1).replace(",", ".")))
                        hit = True
                        line = blank(line, m)
            for kind, rx in don_before + don_after:
                for m in list(rx.finditer(line)):
                    add(rec, kind, float(m.group(1).replace(",", ".")))
                    hit = True
                    line = blank(line, m)
            for al, kind, it in specs:
                body = self._alias_body(al)
                before = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(?:[хx×]\s*)?(?:%s)" % body)
                after = re.compile(
                    r"(?<!\w)(?:%s)\s*[:=\-–—хx×]?\s*(\d+(?:[.,]\d+)?)(?!\d|[.,]\d|\s*%%)" % body
                )
                for rx in (before, after):
                    for m in list(rx.finditer(line)):
                        n = float(m.group(1).replace(",", "."))
                        if kind == "item":
                            add(rec, "item", n, it["name"], special_flood)
                        else:
                            add(rec, "issues", n)
                        hit = True
                        line = blank(line, m)
            return hit

        per_line = {}
        expect_hours = False
        for idx, nl in enumerate(nlines):
            if "итог" in re.sub(r"[\W_]+", "", nl):
                m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*%", nl) or re.search(r"(-?\d+(?:[.,]\d+)?)", nl)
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
            # «Часы» на одной строке, число — на следующей
            if expect_hours and re.fullmatch(r"\d+(?:[.,]\d+)?", s):
                add(rec, "hours", float(s.replace(",", ".")))
            expect_hours = bool(_HOUR_LABEL.fullmatch(s))
            parse_line(main, rec, special_flood)
            for p in paren:
                pure = _only_hours(p)
                # «10:00-20:00 (10 часов)», «10 часов (10:00-20:00)» — та же смена, не суммируем
                if pure is not None and rec["hours"] > 0 and abs(pure - rec["hours"]) < 1e-6:
                    continue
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
        """Возвращает {"total", "text" (подробный расчёт), "lines" {номер_строки: %},
        "fix" {номер_строки: %}} для строк, где процент уже стоял, или None."""
        p = self._parse(text)
        if not p["found"]:
            return None
        items = self._items()
        uniq, seen_names = [], set()
        for it in items:
            if it["name"] in seen_names:            # одинаковые названия — считаем один раз
                continue
            seen_names.add(it["name"])
            uniq.append(it)
        items = uniq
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

        def unit_of(it, base_rate=None):
            """Цена одной единицы: база × х2 (только в выходные) + бонус эмодзи.

            Бонус прибавляется ПОСЛЕ умножения на х2 (20%×2 + 4% = 44%),
            поэтому в выходные он не удваивается.
            Возвращает (значение, подпись для разбора)."""
            base = it["rate"] if base_rate is None else base_rate
            m = mult if (weekend and it["x2"]) else 1.0
            b = bonus if (it["bonus"] and base > 0) else 0.0
            if m != 1 and base:
                label = "(%s%%×%s" % (fmt(base), fmt(m))
                label += (" + %s%%" % fmt(b)) if b else ""
                label += ")"
            else:
                label = "%s%%" % fmt(base + b)
            return base * m + b, label

        def value_of(rec):
            v = 0.0
            for name, n in rec["items"].items():
                it = by_name[name]
                if name == "Флуд режим":
                    special_n = min(n, rec["flood_special"])
                    regular_n = n - special_n
                    v += regular_n * unit_of(it)[0]
                    v += special_n * unit_of(it, base_rate=100)[0]
                else:
                    v += n * unit_of(it)[0]
            v += rec["issues"] * issue_rate * mult
            v += rec["hours"] * hour_rate
            v += rec["coins"] * coin_rate * dmult
            v += rec["euros"] * euro_rate * dmult
            return v

        def mtxt(applied):
            return " × %s" % fmt(mult) if (weekend and applied and mult != 1) else ""

        def issue_label():
            return "(%s%%×%s)" % (fmt(issue_rate), fmt(mult)) if (weekend and mult != 1) else "%s%%" % fmt(issue_rate)

        rows = []
        total = 0.0

        for it in items:
            n = p["counts"][it["name"]]
            if not n:
                continue
            if it["name"] == "Флуд режим":
                special_n = min(n, p["flood_special"])
                regular_n = n - special_n
                if regular_n:
                    unit, label = unit_of(it)
                    val = regular_n * unit
                    total += val
                    rows.append("• %s (обычный): %s × %s = <b>%s%%</b>" % (
                        utils.escape_html(it["name"]), fmt(regular_n), label, fmt(val)))
                if special_n:
                    unit, label = unit_of(it, base_rate=100)
                    val = special_n * unit
                    total += val
                    rows.append("• %s (Давай поженимся / Разведёмся / Бункер): "
                                "%s × %s = <b>%s%%</b>" % (
                        utils.escape_html(it["name"]), fmt(special_n), label, fmt(val)))
            else:
                unit, label = unit_of(it)
                val = n * unit
                total += val
                rows.append("• %s: %s × %s = <b>%s%%</b>" % (
                    utils.escape_html(it["name"]), fmt(n), label, fmt(val)))

        if p["issues"]:
            val = p["issues"] * issue_rate * mult
            total += val
            rows.append("• 📦 Выдачи: %s × %s = <b>%s%%</b>" % (
                fmt(p["issues"]), issue_label(), fmt(val)))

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

        line_vals, fix_vals = {}, {}
        for i, rec in p["lines"].items():
            v = value_of(rec)
            if abs(v) <= 1e-9:
                continue
            # у строк, где процент уже стоит, значение не дописываем, а исправляем
            (fix_vals if rec["has_pct"] else line_vals)[i] = v

        return {"total": total, "text": "\n".join(out), "lines": line_vals, "fix": fix_vals}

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

    @staticmethod
    def _replace(raw, ents, start, end, ins):
        """Заменяет raw[start:end] (позиции в символах) на ins, правя entities."""
        s16 = len(raw[:start].encode("utf-16-le")) // 2
        e16 = len(raw[:end].encode("utf-16-le")) // 2
        ins16 = len(ins.encode("utf-16-le")) // 2
        delta = ins16 - (e16 - s16)
        new_ents = []
        for e in ents:
            o, l = e.offset, e.length
            if o + l <= s16:                       # до замены — без изменений
                new_ents.append(e)
            elif o >= e16:                         # после замены — сдвиг
                new_ents.append(e.model_copy(update={"offset": o + delta}))
            else:                                  # пересекается — растягиваем/сжимаем
                new_o = min(o, s16)
                new_end = max(o + l, e16) + delta
                if new_end > new_o:
                    new_ents.append(e.model_copy(update={"offset": new_o, "length": new_end - new_o}))
        return raw[:start] + ins + raw[end:], new_ents

    def _report_html(self, raw, ents, line_vals, total, fix_vals=None):
        """
        Оригинал отчёта (формат сохраняется):
          • у строк с начислениями дописан их процент,
          • у строк, где процент уже стоял (отчёт считали раньше), значение исправлено,
          • в строку «итог» подставлена сумма (или исправлена).
        Возвращает (html, новый_текст).
        """
        raw = raw or ""
        ents = list(ents or [])
        lines = raw.split("\n")
        tpl = self._line_tpl()
        value = "%s%%" % fmt(total)
        fix_vals = fix_vals or {}

        starts, acc = [], 0
        for l in lines:
            starts.append(acc)
            acc += len(l) + 1

        idx, fill = None, False
        for i, l in enumerate(lines):
            letters = re.sub(r"[\W_]+", "", _norm(l))
            if "итог" in letters:
                idx = i
                # «итог», «итог:», «итого» — пустые; «итог 450%» — уже заполнен
                fill = letters.split("итог", 1)[1] in ("", "о")
                break

        # 1) исправляем проценты, которые уже стоят в отчёте
        edits = []  # (начало, конец, новый текст)
        for i, v in fix_vals.items():
            if i == idx or i >= len(lines):
                continue
            m = re.search(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*%\s*$", lines[i])
            if m:
                edits.append((starts[i] + m.start(), starts[i] + m.end(), "%s%%" % fmt(v)))
        if idx is not None and not fill:
            m = re.search(r"(?<![\d.,])(-?\d+(?:[.,]\d+)?)\s*%?\s*$", lines[idx])
            if m:
                edits.append((starts[idx] + m.start(), starts[idx] + m.end(), value))

        if edits:
            for s, e, txt in sorted(edits, reverse=True):
                raw, ents = self._replace(raw, ents, s, e, txt)
            lines = raw.split("\n")
            starts, acc = [], 0
            for l in lines:
                starts.append(acc)
                acc += len(l) + 1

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
            # «итог» уже заполнен — значение исправили выше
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
        html, new_raw = self._report_html(raw, ents, res["lines"], res["total"], res.get("fix"))
        first = await self._reply_html(message, html, new_raw)
        if self.config["show_breakdown"]:
            await first.reply(res["text"], parse_mode="HTML")

    # ---------------------------------------------------------------- help

    def _help_text(self):
        Q, SEC = utils.quote, utils.section
        esc = utils.escape_html
        blocks = [
            "📖 <b>Как считаются проценты</b>\n"
            "Участник присылает отчёт, а админ <b>отвечает на него командой</b> <code>.%</code> "
            "(или <code>/pcalc</code>). Сам по себе бот на сообщения не реагирует.\n"
            "<i>Блоки ниже свёрнуты — нажми, чтобы раскрыть.</i>"
        ]

        sample = "24.11.26\n10 часов смен\n10 выдач\n5 приглашений (2 КП 3 ЗП)\nитог"
        ex = ["Отчёт:", "<code>%s</code>" % esc(sample)]
        try:
            res = self._calc(sample, False)
            if res:
                _, shown = self._report_html(sample, [], res["lines"], res["total"], res.get("fix"))
                ex += ["", "Бот ответит двумя сообщениями. Первое — отчёт с процентами:",
                       "<code>%s</code>" % esc(shown), "Второе — подробный расчёт."]
        except Exception:
            logger.exception("help example failed")
        ex.append("Любые красивые шрифты понимаю, оформление не меняю.")
        blocks.append(SEC("📝 <b>Пример</b>", ex))

        rows = []
        for it in self._items():
            tags = ""
            if it["bonus"] and it["rate"] > 0:
                tags += " +бонус"
            if not it["x2"]:
                tags += " (без х2)"
            rate = "%s%%" % fmt(it["rate"])
            if it["name"] == "Флуд режим":
                rate += " обычно; 100% за Давай поженимся / Разведёмся / Бункер"
            rows.append("• %s — <b>%s</b>%s [%s]" % (esc(it["name"]), rate, tags, esc(", ".join(it["aliases"]))))
        blocks.append(SEC("💎 <b>За единицу</b>", rows))

        rows, prev = [], 0
        for limit, rate in self._tiers(self.config["issue_tiers"]):
            rng = "%s+" % fmt(prev + 1) if limit >= INF else "%s–%s" % (fmt(prev + 1), fmt(limit))
            rows.append("• %s — по <b>%s%%</b>" % (rng, fmt(rate)))
            prev = limit
        blocks.append(SEC("📦 <b>Выдачи</b> <i>(ставка зависит от общего числа)</i>", rows))

        rows, prev = [], 0
        for limit, rate in self._tiers(self.config["hour_tiers"]):
            rng = "от %s ч" % fmt(prev + 1) if limit >= INF else "%s–%s ч" % (fmt(prev + 1), fmt(limit))
            rows.append("• %s — по <b>%s%%</b>" % (rng, fmt(rate)))
            prev = limit
        blocks.append(SEC("⏰ <b>Смены в будни</b> <i>(за каждый час)</i>", rows))

        blocks.append(SEC("⏰ <b>Как понимаю время</b>", [
            "• <code>10 часов</code>, <code>10ч</code>, <code>1,5 ч</code>, <code>Часы: 8</code>, <code>часов — 8</code>, <code>Смены: 10</code>",
            "• диапазон: <code>10:00–20:00</code>, <code>10-20</code>, <code>с 10 до 20</code>, "
            "<code>с 10 вечера до 6 утра</code> (ночная смена считается через полночь)",
            "• <code>8 часов 30 минут</code>, <code>10ч30м</code>, <code>полчаса</code>, <code>полтора часа</code>",
            "• <code>2 смены по 5 часов</code> → 10 часов",
            "• «Часы» на одной строке, число — на следующей.",
        ]))

        blocks.append(SEC("📅 <b>Выходные (сб/вс)</b>", [
            "Всё ×%s, кроме смен." % fmt(self.config["weekend_multiplier"]),
            "Смена — по %s%% за час (без х2)." % fmt(self.config["weekend_hour_rate"]),
            "Выходной определяется по дате в отчёте (дд.мм.гг или дд.мм).",
        ]))

        step = float(self.config["euro_step"]) or 100.0
        blocks.append(SEC("🎁 <b>Донат</b> <i>(монеты 🪙 / евро 💶)</i>", [
            "• 1 монета 🪙 — <b>%s%%</b>" % fmt(self.config["coin_rate"]),
            "• %s евро 💶 — <b>%s%%</b>" % (fmt(step), fmt(self.config["euro_rate"])),
            "В отчёте: <code>1 монета</code> или <code>100 евро</code> (понимаю [%s] и [%s])." % (
                esc(", ".join(self._words("coin_words"))), esc(", ".join(self._words("euro_words")))),
            "В выходные х%s." % fmt(self.config["weekend_multiplier"]) if self.config["donate_x2"]
            else "В выходные не умножается.",
        ]))

        pack = str(self.config["emoji_pack"]).strip()
        if pack:
            pack = pack.rstrip("/").split("/")[-1]
            blocks.append(SEC("✨ <b>Бонус эмодзи</b>", [
                "+%s%% к ставке, если рядом с ником стоит премиум эмодзи из пака "
                "<a href=\"https://t.me/addemoji/%s\">%s</a>." % (fmt(self.config["emoji_bonus"]), pack, pack),
                "Прибавляется после умножения на х2 и сам не удваивается: "
                "ЗП в выходные = 20%%×2 + %s%% = %s%%." % (
                    fmt(self.config["emoji_bonus"]), fmt(20 * 2 + float(self.config["emoji_bonus"]))),
                "Не идёт к донату, выдачам, турнирам и призам за актив.",
            ]))

        extra = str(self.config["help_extra"]).strip()
        if extra:
            blocks.append(extra)
        return "\n\n".join(blocks)

    # ---------------------------------------------------------------- handlers

    async def _context_ok(self, message):
        """Личка (доступ уже проверен общим фильтром бота) или одна из разрешённых групп."""
        if message.from_user is None:
            return False
        if message.chat.type == "private":
            return True
        return message.chat.id in await self._allowed_ids()

    async def _calc_and_send(self, message):
        """Общая логика .% и /pcalc: отчёт берётся из ответа на сообщение или из текста после команды."""
        reply = message.reply_to_message
        if reply is not None and utils.text_of(reply):
            raw, ents, target = utils.text_of(reply), utils.entities_of(reply), reply
            uid = reply.from_user.id if reply.from_user and not reply.from_user.is_bot else None
        else:
            raw, ents, target, uid = utils.get_args_raw(message), utils.entities_of(message), message, None
            if raw:
                # entities считаются от начала всего сообщения — со смещением после команды не дружим:
                # для ручного текста форматирование не переносим
                ents = []
        if not raw:
            await utils.answer(
                message,
                "ℹ️ Ответь командой <code>.%</code> на сообщение с отчётом "
                "или напиши отчёт после команды:\n<code>.% 24.11.26\n10 выдач\nитог</code>",
            )
            return
        if MARK in raw:
            await utils.answer(message, "ℹ️ Это уже расчёт бота — ответь командой на сам отчёт.")
            return
        if uid is None and message.from_user:
            uid = message.from_user.id      # свой текст — бонус по автору команды
        bonus_on = await self._has_emoji_bonus(uid) if uid else False
        res = self._calc(raw, bonus_on)
        if not res:
            await utils.answer(message, "🤷 Не нашёл в отчёте ничего для подсчёта.")
            return
        await self._send_result(target, raw, ents, res)

    @command(
        "%", aliases=("процент",),
        doc=".% — ответом на отчёт: посчитать проценты (справка — /percent)",
    )
    async def percent_calc(self, message):
        if not await self._context_ok(message):
            return
        await self._calc_and_send(message)

    @command("percent", doc="/percent — 📖 как считаются проценты, ставки и формат отчёта")
    async def percentcmd(self, message):
        if not await self._context_ok(message):
            return
        await message.reply(self._help_text(), parse_mode="HTML")

    @command("pcalc", doc="/pcalc [ответом на отчёт или текст] — 🧮 посчитать проценты (то же, что .%)")
    async def pcalc(self, message):
        if not await self._context_ok(message):
            return
        await self._calc_and_send(message)
