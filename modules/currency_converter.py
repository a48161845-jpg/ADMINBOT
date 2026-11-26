# -*- coding: utf-8 -*-
# requires: aiohttp pillow
"""CurrencyConverter 3.0 — конвертер валют для Telegram-бота.

• Находит суммы в сообщениях (алиасы, ISO-коды, символы, «100к», «5 долларов
  50 центов») и показывает конвертацию в нужные валюты.
• Распознаёт суммы и валюты на картинках: ценники, чеки, скриншоты, купюры
  (/curimg или автоматически). Движки: ИИ-vision (OpenAI-совместимый API),
  Tesseract (локально) и OCR.space.
• Калькулятор, оповещения по курсу, надёжное получение курсов из нескольких
  источников с объединением и кешем на диске.
"""

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import re
import shutil
import time
from collections import OrderedDict
from datetime import datetime
from html import escape
from typing import Dict, List, Optional, Tuple

import aiohttp

from core import ConfigValue, Module, ModuleConfig, command, utils, validators, watcher

logger = logging.getLogger(__name__)

# =================================================================
# КОНСТАНТЫ
# =================================================================

RATES_URL = "https://api.frankfurter.dev/v2/rates?base=EUR"
BACKUP_RATES_URL = (
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/"
    "v1/currencies/eur.json"
)
BACKUP_RATES_URL_2 = "https://latest.currency-api.pages.dev/v1/currencies/eur.json"
ER_API_URL = "https://open.er-api.com/v6/latest/EUR"
DB_NAMESPACE = "CurrencyConverter"
REQUEST_TIMEOUT = 15
REQUEST_HEADERS = {"User-Agent": "TgBot-CurrencyConverter/3.0"}

REQUIRED_CURRENCIES = {"RUB", "KZT", "BYN", "USD", "EUR", "CNY", "UZS", "UAH"}


MAX_AMOUNT = 10_000_000_000
CONTEXT_WINDOW = 30          # сколько символов смотрим вокруг найденной валюты
DEDUP_DISTANCE = 3           # минимальное расстояние между "разными" совпадениями
MULT_LOOKUP_WINDOW = 14      # окно поиска множителя (к/тыс/млн/млрд) рядом с числом

DEFAULT_ALLOWED_CHATS = ""
DEFAULT_TARGET_CURRENCIES = "RUB KZT BYN USD EUR CNY UZS UAH"
DEFAULT_MAX_AUTO_RESULTS = 5
DEFAULT_ALERT_INTERVAL = 300
MAX_PROCESSED_CACHE = 500

# --- форматирование и ввод -------------------------------------------
THIN_SPACE = "\u00a0"  # неразрывный пробел для разрядов: число не рвётся на строки
SPACE_TRANS = str.maketrans(
    {"\u00a0": " ", "\u2007": " ", "\u2009": " ", "\u202f": " "}
)
MAX_SCAN_LENGTH = 6000

# валюты, у которых дробная часть при сумме от 10 только мешает
NO_DECIMAL_CURRENCIES = {
    "JPY", "KRW", "VND", "IDR", "UZS", "CLP", "COP", "HUF", "ISK", "KZT", "AMD",
}

# короткие коды, совпадающие с английскими словами ("try", "all", "pen"...):
# принимаются только заглавными — "5 TRY" это лира, а "try 5 times" нет
AMBIGUOUS_UPPER_ALIASES = {"all", "try", "pen", "bob", "cop", "ron", "sar", "gel"}

# --- картинки / OCR ----------------------------------------------------
IMAGE_MAX_BYTES = 12 * 1024 * 1024
OCR_TIMEOUT = 40
OCRSPACE_URL = "https://api.ocr.space/parse/image"
OCRSPACE_DEMO_KEY = "helloworld"
OCRSPACE_MAX_BYTES = 1_000_000          # лимит бесплатного тарифа OCR.space
VISION_MAX_BYTES = 4_000_000
DEFAULT_VISION_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_VISION_MODEL = "gpt-4o-mini"
IMAGE_CACHE_SIZE = 64
IMAGE_COMMAND_LIMIT = 10                # максимум найденных сумм в /curimg
IMAGE_CONCURRENCY = 2

BACKEND_NAMES = {
    "vision": "ИИ-vision",
    "tesseract": "Tesseract",
    "ocrspace": "OCR.space",
}

# OCR часто читает «₽» как «Р»/«P»/«р.» — применяем только если иначе
# на картинке не нашлось ни одной суммы
RUBLE_OCR_RE = re.compile(r"(\d)[ \t]*[РPр]\.?(?![A-Za-zА-Яа-я])")

VISION_PROMPT = (
    "You extract money amounts from images: price tags, receipts, menus, "
    "screenshots, banknotes and coins. Reply with ONLY a JSON object: "
    '{"items":[{"amount":<number>,"currency":"<ISO 4217 code>"}]}. '
    "Rules: amount is a plain number in main currency units (decimal point, "
    "no spaces or thousands separators); for banknotes and coins use the face "
    "value and the issuing currency; skip numbers without a clear currency "
    "(quantities, dates, phone numbers, percentages); list each distinct "
    'amount once; if nothing is found reply {"items":[]}.'
)

# Число сразу перед позицией валюты: "100 USD", "100$", "1.200.000 USD"
NUMBER_CORE = (
    r"\d{1,3}(?:\.\d{3})+(?:,\d+)?"    # 1.200.000  /  1.200.000,50
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"   # 1,200,000  /  1,200,000.50
    r"|\d{1,3}(?: \d{3})+(?:[.,]\d+)?" # 1 200 000  /  1 200 000,50
    r"|\d+(?:[.,]\d+)?"                # 100  /  100.50  /  100,50
)
NUMBER_BEFORE_RE = re.compile(rf"({NUMBER_CORE})\s*$")
# Число сразу после позиции валюты: "USD 100", "$100"
NUMBER_AFTER_RE = re.compile(rf"\s*({NUMBER_CORE})")

# Слово-триггер для запроса курса без суммы в обычном чате: "какой курс USD?"
RATE_KEYWORD_RE = re.compile(r"курс[а-я]*|rate|exchange", re.IGNORECASE)


# =================================================================
# КАЛЬКУЛЯТОР И «ПРИБЫЛЬ»
# =================================================================

EXPR_TOKEN_RE = re.compile(
    rf"(?P<ws>\s+)|(?P<num>{NUMBER_CORE})|(?P<pct>%)|(?P<op>[+\-−–—*×÷/^])"
    r"|(?P<mul>(?<![A-Za-zА-Яа-я])[xх](?![A-Za-zА-Яа-я]))"
    r"|(?P<of>(?<![A-Za-zА-Яа-я])(?:от|of)(?![A-Za-zА-Яа-я]))"
    r"|(?P<par>[()])",
    re.IGNORECASE,
)
EXPR_OPS = {
    "+": "+", "-": "-", "−": "-", "–": "-", "—": "-",
    "*": "*", "×": "*", "/": "/", "÷": "/", "^": "^",
}
EXPR_PREFIX_RE = re.compile(
    r"^\s*(?:посчитай(?:те)?|сколько\s+будет|сколько|calc|calculate|=)\s*",
    re.IGNORECASE,
)
EXPR_SUFFIX_RE = re.compile(r"[\s=?!.]*$")
MAX_EXPR_TOKENS = 60

class CalcError(Exception):
    """Ошибка вычисления в калькуляторе (с понятным пользователю текстом)."""

# =================================================================
# МНОЖИТЕЛИ ("100к", "5 тыс", "1.5 млн", "2kk") — распознаются только
# вплотную к числу и валюте, поэтому риск ложных срабатываний минимален.
# =================================================================

MULTIPLIERS: Dict[str, float] = {
    "к": 1_000, "k": 1_000,
    "тыс": 1_000, "тыс.": 1_000,
    "тысяча": 1_000, "тысячи": 1_000, "тысяч": 1_000,
    "косарь": 1_000, "косаря": 1_000, "косарей": 1_000,
    "млн": 1_000_000, "млн.": 1_000_000,
    "миллион": 1_000_000, "миллиона": 1_000_000, "миллионов": 1_000_000,
    "лям": 1_000_000, "ляма": 1_000_000, "лямов": 1_000_000,
    "kk": 1_000_000, "m": 1_000_000, "mm": 1_000_000,
    "млрд": 1_000_000_000, "млрд.": 1_000_000_000,
    "миллиард": 1_000_000_000, "миллиарда": 1_000_000_000,
    "миллиардов": 1_000_000_000,
    "b": 1_000_000_000, "bn": 1_000_000_000,
}

# =================================================================
# ОТОБРАЖЕНИЕ ВАЛЮТ (флаг + символ) — используется для любой валюты,
# которую можно указать в TargetCurrencies или как явную цель в /cur
# =================================================================

CURRENCY_DISPLAY: Dict[str, Tuple[str, str]] = {
    "RUB": ("🇷🇺", "₽"), "KZT": ("🇰🇿", "₸"), "BYN": ("🇧🇾", "Br"),
    "USD": ("🇺🇸", "$"), "EUR": ("🇪🇺", "€"), "CNY": ("🇨🇳", "¥"),
    "UZS": ("🇺🇿", "сум"), "UAH": ("🇺🇦", "₴"), "GBP": ("🇬🇧", "£"),
    "CHF": ("🇨🇭", "Fr"), "PLN": ("🇵🇱", "zł"), "CZK": ("🇨🇿", "Kč"),
    "SEK": ("🇸🇪", "kr"), "NOK": ("🇳🇴", "kr"), "DKK": ("🇩🇰", "kr"),
    "ISK": ("🇮🇸", "kr"), "HUF": ("🇭🇺", "Ft"), "RON": ("🇷🇴", "lei"),
    "BGN": ("🇧🇬", "лв"), "TRY": ("🇹🇷", "₺"), "GEL": ("🇬🇪", "₾"),
    "AMD": ("🇦🇲", "դր"), "AZN": ("🇦🇿", "₼"), "KGS": ("🇰🇬", "с"),
    "TJS": ("🇹🇯", "SM"), "MDL": ("🇲🇩", "L"), "JPY": ("🇯🇵", "¥"),
    "KRW": ("🇰🇷", "₩"), "INR": ("🇮🇳", "₹"), "THB": ("🇹🇭", "฿"),
    "VND": ("🇻🇳", "₫"), "IDR": ("🇮🇩", "Rp"), "MYR": ("🇲🇾", "RM"),
    "SGD": ("🇸🇬", "$"), "HKD": ("🇭🇰", "$"), "AUD": ("🇦🇺", "$"),
    "CAD": ("🇨🇦", "$"), "NZD": ("🇳🇿", "$"), "BRL": ("🇧🇷", "R$"),
    "MXN": ("🇲🇽", "$"), "ARS": ("🇦🇷", "$"), "CLP": ("🇨🇱", "$"),
    "COP": ("🇨🇴", "$"), "ZAR": ("🇿🇦", "R"), "EGP": ("🇪🇬", "£"),
    "ILS": ("🇮🇱", "₪"), "AED": ("🇦🇪", "د.إ"), "SAR": ("🇸🇦", "﷼"),
    "QAR": ("🇶🇦", "﷼"), "KWD": ("🇰🇼", "د.ك"), "BHD": ("🇧🇭", ".د.ب"),
    "OMR": ("🇴🇲", "﷼"), "RSD": ("🇷🇸", "дин"), "ALL": ("🇦🇱", "L"),
    "BAM": ("🇧🇦", "KM"), "MKD": ("🇲🇰", "ден"), "UYU": ("🇺🇾", "$"),
    "PEN": ("🇵🇪", "S/"), "BOB": ("🇧🇴", "Bs"), "CRC": ("🇨🇷", "₡"),
}

# =================================================================
# СИМВОЛЫ ВАЛЮТ (обрабатываются отдельно от текстовых алиасов)
# =================================================================

SYMBOL_CURRENCIES: Dict[str, str] = {
    "$": "USD", "₽": "RUB", "₸": "KZT", "€": "EUR", "£": "GBP",
    "₴": "UAH", "¥": "CNY", "₹": "INR", "₺": "TRY", "฿": "THB",
    "₫": "VND", "₪": "ILS", "₼": "AZN", "¢": "USD",
}

# Символы-подвалюты: сколько основных единиц в одном символе
SYMBOL_FACTORS: Dict[str, float] = {"¢": 0.01}

# =================================================================
# АЛИАСЫ ВАЛЮТ (текстовые/буквенные, без символов — они выше)
# =================================================================

CURRENCY_ALIASES: Dict[str, List[str]] = {
    "RUB": ["RUB", "руб", "руб.", "рубль", "рубля", "рублей", "рублях",
            "рублями", "рубли", "рублю", "российский рубль", "российские рубли", "₽"],
    "KZT": ["KZT", "тг", "тнг", "тенге", "тенгах", "тенгами",
            "казахстанский тенге", "казахстанские тенге", "₸"],
    "BYN": ["BYN", "byn", "бел руб", "бел. руб", "бун", "белорусский рубль",
            "белорусские рубли", "белорусских рублей", "белорусских рубля", "Br"],
    "USD": ["USD", "usd", "доллар", "доллара", "долларов", "долларах",
            "долларами", "доллары", "доллару", "американский доллар", "американские доллары",
            "американских долларов", "бакс", "бакса", "баксов", "US$", "$"],
    "EUR": ["EUR", "eur", "евро", "еврах", "еврами", "€"],
    "CNY": ["CNY", "cny", "RMB", "rmb", "юань", "юаня", "юаней", "юанях",
            "юанями", "юани", "юаню", "китайский юань", "китайские юани", "китайского юаня",
            "китайских юаней", "¥"],
    "UZS": ["UZS", "uzs", "сум", "сума", "сумов", "сумах", "сумами",
            "узбекский сум", "узбекские сумы", "узбекских сумов"],
    "UAH": ["UAH", "uah", "гривна", "гривны", "гривен", "гривне", "гривнах",
            "гривнами", "украинская гривна", "украинские гривны",
            "украинских гривен", "₴"],
    "GBP": ["GBP", "gbp", "фунт", "фунта", "фунтов", "фунтах", "фунту",
            "фунт стерлингов", "фунтов стерлингов", "британский фунт",
            "британские фунты", "£"],
    "CHF": ["CHF", "chf", "франк", "франка", "франков", "франках",
            "швейцарский франк", "швейцарские франки", "швейцарских франков"],
    "PLN": ["PLN", "pln", "злотый", "злотого", "злотых", "злотые",
            "польский злотый", "польские злотые", "польских злотых", "zł"],
    "CZK": ["CZK", "czk", "чешская крона", "чешские кроны", "чешских крон", "Kč"],
    "SEK": ["SEK", "sek", "шведская крона", "шведские кроны", "шведской кроны",
            "шведских крон", "шведских кронах", "шведскими кронами"],
    "NOK": ["NOK", "nok", "норвежская крона", "норвежские кроны",
            "норвежской кроны", "норвежских крон", "норвежских кронах",
            "норвежскими кронами"],
    "DKK": ["DKK", "dkk", "датская крона", "датские кроны", "датской кроны",
            "датских крон", "датских кронах", "датскими кронами"],
    "ISK": ["ISK", "isk", "исландская крона", "исландские кроны",
            "исландской кроны", "исландских крон", "исландских кронах",
            "исландскими кронами"],
    "HUF": ["HUF", "huf", "форинт", "форинта", "форинтов", "венгерский форинт",
            "венгерские форинты", "венгерских форинтов"],
    "RON": ["RON", "ron", "румынский лей", "румынские леи", "румынских леев"],
    "BGN": ["BGN", "bgn", "болгарский лев", "болгарские левы", "болгарских левов"],
    "TRY": ["TRY", "try", "лира", "лиры", "лир", "лирах", "турецкая лира",
            "турецкие лиры", "турецких лир", "₺"],
    "GEL": ["GEL", "gel", "лари", "лар", "грузинский лари"],
    "AMD": ["AMD", "amd", "драм", "драма", "драмов", "армянский драм",
            "армянские драмы", "армянских драмов"],
    "AZN": ["AZN", "azn", "манат", "маната", "манатов", "азербайджанский манат",
            "азербайджанские манаты", "₼"],
    "KGS": ["KGS", "kgs", "сом", "сома", "сомов", "сомах", "сомами",
            "кыргызский сом", "киргизский сом"],
    "TJS": ["TJS", "tjs", "сомони", "сомоний", "таджикский сом"],
    "MDL": ["MDL", "mdl", "молдавский лей", "молдавские леи", "молдавских леев"],
    "JPY": ["JPY", "jpy", "иена", "иены", "иен", "иенах", "японская иена",
            "японские иены", "японских иен"],
    "KRW": ["KRW", "krw", "вона", "воны", "вон", "вонах", "корейская вона",
            "корейские воны", "корейских вон"],
    "INR": ["INR", "inr", "рупия", "рупии", "рупий", "индийская рупия",
            "индийские рупии", "индийских рупий", "₹"],
    "THB": ["THB", "thb", "бат", "бата", "батов", "тайский бат",
            "тайские баты", "฿"],
    "VND": ["VND", "vnd", "донг", "донга", "донгов", "вьетнамский донг",
            "вьетнамские донги", "₫"],
    "IDR": ["IDR", "idr", "индонезийская рупия", "индонезийские рупии",
            "индонезийских рупий"],
    "MYR": ["MYR", "myr", "ринггит", "малайзийский ринггит",
            "малайзийские ринггиты"],
    "SGD": ["SGD", "sgd", "сингапурский доллар", "сингапурские доллары",
            "сингапурских долларов", "S$"],
    "HKD": ["HKD", "hkd", "гонконгский доллар", "гонконгские доллары",
            "гонконгских долларов", "HK$"],
    "AUD": ["AUD", "aud", "австралийский доллар", "австралийские доллары",
            "австралийских долларов", "A$"],
    "CAD": ["CAD", "cad", "канадский доллар", "канадские доллары",
            "канадских долларов", "C$"],
    "NZD": ["NZD", "nzd", "новозеландский доллар", "новозеландские доллары",
            "новозеландских долларов", "NZ$"],
    "BRL": ["BRL", "brl", "реал", "реала", "реалов", "бразильский реал",
            "бразильские реалы", "бразильских реалов", "R$"],
    "MXN": ["MXN", "mxn", "мексиканское песо", "мексиканские песо"],
    "ARS": ["ARS", "ars", "аргентинское песо", "аргентинские песо"],
    "CLP": ["CLP", "clp", "чилийское песо", "чилийские песо"],
    "COP": ["COP", "cop", "колумбийское песо", "колумбийские песо"],
    "ZAR": ["ZAR", "zar", "рэнд", "рэнда", "рэндов", "южноафриканский рэнд"],
    "EGP": ["EGP", "egp", "египетский фунт", "египетские фунты",
            "египетских фунтов"],
    "ILS": ["ILS", "ils", "шекель", "шекеля", "шекелей", "израильский шекель",
            "израильские шекели", "₪"],
    "AED": ["AED", "aed", "дирхам", "дирхама", "дирхамов", "дирхамы",
            "дирхам ОАЭ"],
    "SAR": ["SAR", "sar", "саудовский риял", "саудовские риалы",
            "саудовских риалов"],
    "QAR": ["QAR", "qar", "катарский риал", "катарские риалы",
            "катарских риалов"],
    "KWD": ["KWD", "kwd", "кувейтский динар", "кувейтские динары",
            "кувейтских динаров"],
    "BHD": ["BHD", "bhd", "бахрейнский динар", "бахрейнские динары",
            "бахрейнских динаров"],
    "OMR": ["OMR", "omr", "оманский риал", "оманские риалы",
            "оманских риалов"],
    "RSD": ["RSD", "rsd", "сербский динар", "сербские динары",
            "сербских динаров"],
    "ALL": ["ALL", "all", "албанский лек", "албанские леки",
            "албанских леков"],
    "BAM": ["BAM", "bam", "боснийская марка", "конвертируемая марка"],
    "MKD": ["MKD", "mkd", "денар", "денара", "денаров", "македонский денар"],
    "UYU": ["UYU", "uyu", "уругвайское песо", "уругвайские песо"],
    "PEN": ["PEN", "pen", "перуанский соль", "перуанские соли", "соли", "солей"],
    "BOB": ["BOB", "bob", "боливиано", "боливийский боливиано"],
    "CRC": ["CRC", "crc", "костариканский колон", "костариканские колоны",
            "колон"],
}


# alias(lower) -> сколько основных единиц валюты в одной единице алиаса
ALIAS_FACTORS: Dict[str, float] = {}

# =================================================================
# ПОДВАЛЮТЫ (центы, копейки и т.п.): "50 центов" = 0.5 USD
# код основной валюты: (сколько основных единиц в подвалюте, [алиасы])
# =================================================================

SUBUNITS: Dict[str, Tuple[float, List[str]]] = {
    "USD": (0.01, ["цент", "цента", "центов", "центы", "центах", "центами",
                   "cent", "cents", "¢"]),
    "EUR": (0.01, ["евроцент", "евроцента", "евроцентов", "евроценты",
                   "eurocent", "eurocents", "euro cent", "euro cents"]),
    "RUB": (0.01, ["копейка", "копейки", "копеек", "копейку", "копейке",
                   "копейкой", "коп", "коп."]),
    "BYN": (0.01, ["белорусская копейка", "белорусские копейки",
                   "белорусских копеек"]),
    "UAH": (0.01, ["украинская копейка", "украинские копейки",
                   "украинских копеек", "копійка", "копійки", "копійок"]),
    "KZT": (0.01, ["тиын", "тиына", "тиынов", "тиыны"]),
    "UZS": (0.01, ["тийин", "тийина", "тийинов", "тийины"]),
    "KGS": (0.01, ["тыйын", "тыйына", "тыйынов"]),
    "GBP": (0.01, ["пенни", "пенс", "пенса", "пенсов", "penny", "pence"]),
    "PLN": (0.01, ["грош", "гроша", "грошей", "гроши", "grosz", "groszy"]),
    "CNY": (0.1, ["цзяо", "jiao"]),
    "CHF": (0.01, ["раппен", "раппена", "раппенов", "rappen"]),
    "BGN": (0.01, ["стотинка", "стотинки", "стотинок"]),
    "GEL": (0.01, ["тетри"]),
    "AZN": (0.01, ["гяпик", "гяпика", "гяпиков"]),
    "TJS": (0.01, ["дирам", "дирама", "дирамов"]),
    "INR": (0.01, ["пайса", "пайсы", "пайс"]),
}

for _code, (_factor, _aliases) in SUBUNITS.items():
    for _alias in _aliases:
        if _alias in SYMBOL_CURRENCIES:
            continue
        ALIAS_FACTORS[_alias.lower()] = _factor
        CURRENCY_ALIASES.setdefault(_code, []).append(_alias)

# алиасы, которые являются именно подвалютой (для склейки "5 долларов 50 центов")
SUBUNIT_ALIASES = {
    a.lower() for _f, als in SUBUNITS.values() for a in als
    if a not in SYMBOL_CURRENCIES
}


def _secret_validator():
    """Скрытое в /cfg поле для ключей."""

    return validators.Hidden(validators.String())


class CurrencyConverterMod(Module):
    """Конвертер валют: распознаёт суммы в сообщениях и показывает курс"""

    name = "CurrencyConverter"

    def __init__(self):
        self.config = ModuleConfig(
            ConfigValue(
                "Enabled",
                True,
                "Включить автоматическую конвертацию в разрешённых чатах",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "AllowPrivate",
                True,
                "Автоматически конвертировать и в личке с ботом",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "CacheTime",
                1800,
                "Кешировать курсы валют столько секунд",
                validator=validators.Integer(minimum=60),
            ),
            ConfigValue(
                "AllowedChats",
                DEFAULT_ALLOWED_CHATS,
                "ID чатов для автоконвертации, через пробел "
                "(управляется командами /curallow / /curdisallow)",
                validator=validators.String(),
            ),
            ConfigValue(
                "TargetCurrencies",
                DEFAULT_TARGET_CURRENCIES,
                "Валюты, в которые конвертируем (коды через пробел), "
                "например: RUB USD EUR GBP TRY — см. /curtargets",
                validator=validators.String(),
            ),
            ConfigValue(
                "AutoCalculator",
                True,
                "Автоматически считать в разрешённых чатах сообщения-выражения "
                "('2+2*3', '(5+3)/2', '15% от 200')",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "MaxAutoResults",
                DEFAULT_MAX_AUTO_RESULTS,
                "Сколько валют максимум показывать в автоответе на сообщение "
                "(в /cur ограничения нет)",
                validator=validators.Integer(minimum=1),
            ),
            ConfigValue(
                "AlertCheckInterval",
                DEFAULT_ALERT_INTERVAL,
                "Как часто проверять оповещения по курсу (/curalert), в секундах",
                validator=validators.Integer(minimum=60),
            ),
            ConfigValue(
                "DecimalSeparator",
                ".",
                "Десятичный разделитель в результатах: «.» или «,»",
                validator=validators.Choice([".", ","]),
            ),
            ConfigValue(
                "ShowRateLine",
                True,
                "Строка «📈 1 USD = 95 RUB» под конвертацией в одну валюту",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "ShowRateTime",
                True,
                "Время обновления курса под результатом команд (/cur, /curimg)",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "AutoImage",
                False,
                "Автоматически искать суммы на картинках в разрешённых чатах. "
                "ВНИМАНИЕ: картинки отправляются во внешний сервис "
                "распознавания (если не используется локальный Tesseract)",
                validator=validators.Boolean(),
            ),
            ConfigValue(
                "OCRBackend",
                "auto",
                "Чем распознавать картинки: auto (vision → tesseract → "
                "ocrspace), vision, tesseract или ocrspace",
                validator=validators.Choice(
                    ["auto", "vision", "tesseract", "ocrspace"]
                ),
            ),
            ConfigValue(
                "OCRSpaceKey",
                OCRSPACE_DEMO_KEY,
                "Ключ OCR.space (бесплатный: ocr.space/ocrapi/freekey). "
                "'helloworld' — общий демо-ключ, быстро упирается в лимиты",
                validator=_secret_validator(),
            ),
            ConfigValue(
                "VisionURL",
                DEFAULT_VISION_URL,
                "Адрес OpenAI-совместимого chat/completions API с поддержкой "
                "картинок (для режима vision; распознаёт и купюры)",
                validator=validators.String(),
            ),
            ConfigValue(
                "VisionKey",
                "",
                "API-ключ для режима vision (пусто — режим выключен)",
                validator=_secret_validator(),
            ),
            ConfigValue(
                "VisionModel",
                DEFAULT_VISION_MODEL,
                "Модель для режима vision",
                validator=validators.String(),
            ),
            ConfigValue(
                "ImageCooldown",
                15,
                "Пауза между автораспознаваниями картинок в одном чате, секунд",
                validator=validators.Integer(minimum=0),
            ),
        )

        self._rates: Optional[Dict[str, float]] = None
        self._rates_time: float = 0.0
        self._rates_lock = asyncio.Lock()

        # (chat_id, message_id), которые уже обработаны — чтобы не отвечать
        # второй раз, если сообщение с суммой отредактировали
        self._processed_messages: "OrderedDict[Tuple[int, int], None]" = OrderedDict()

        self._client = None
        self._alert_task: Optional[asyncio.Task] = None

        # общая HTTP-сессия (не создаём новую на каждый запрос)
        self._session: Optional[aiohttp.ClientSession] = None

        # кеш разобранных настроек: не парсим строку конфига на каждое сообщение
        self._allowed_raw: Optional[str] = None
        self._allowed_cache: set = set()
        self._targets_raw: Optional[str] = None
        self._targets_cache: List[str] = []

        # картинки: кеш результатов, ограничение параллельности, паузы по чатам
        self._image_cache: "OrderedDict[tuple, dict]" = OrderedDict()
        self._image_sem = asyncio.Semaphore(IMAGE_CONCURRENCY)
        self._image_last: Dict[int, float] = {}
        self._bg_tasks: set = set()
        self._tess_ok: Optional[bool] = None

        self._alias_pattern, self._alias_map = self._build_alias_matcher()
        self._alias_factor = ALIAS_FACTORS
        self._symbol_pattern = self._build_symbol_matcher()
        self._mult_trailing_re, self._mult_leading_re = self._build_multiplier_matcher()
        self._build_ocr_matchers()

    # =============================================================
    # ПОДГОТОВКА РЕГУЛЯРНЫХ ВЫРАЖЕНИЙ (один раз при инициализации)
    # =============================================================

    @staticmethod
    def _build_alias_matcher() -> Tuple[re.Pattern, Dict[str, str]]:
        """Строит один объединённый regex для всех текстовых алиасов.

        Вместо прогона текста через ~300 отдельных паттернов (как было
        раньше) делаем один проход по одному скомпилированному regex —
        это на порядки быстрее на длинных сообщениях.
        """

        alias_map: Dict[str, str] = {}

        for code, aliases in CURRENCY_ALIASES.items():
            for alias in aliases:
                if alias in SYMBOL_CURRENCIES:
                    continue
                alias_map[alias.lower()] = code

        # Сортируем по длине по убыванию, чтобы "долларов" не терялся
        # за более коротким "доллар" при альтернации.
        ordered = sorted(alias_map, key=len, reverse=True)
        regular = [a for a in ordered if a not in AMBIGUOUS_UPPER_ALIASES]
        strict = [a.upper() for a in ordered if a in AMBIGUOUS_UPPER_ALIASES]

        body = "|".join(re.escape(alias) for alias in regular)
        strict_body = "|".join(re.escape(alias) for alias in strict)

        # обычные алиасы ловим без учёта регистра, «опасные» английские
        # слова-коды — только в верхнем регистре
        pattern = re.compile(
            rf"(?<![A-Za-zА-Яа-я])(?:(?i:{body})|{strict_body})(?![A-Za-zА-Яа-я])"
        )

        return pattern, alias_map

    @staticmethod
    def _build_symbol_matcher() -> re.Pattern:
        body = "|".join(re.escape(symbol) for symbol in SYMBOL_CURRENCIES)
        return re.compile(body)

    @staticmethod
    def _build_multiplier_matcher() -> Tuple[re.Pattern, re.Pattern]:
        """Regex'ы для множителей ("к", "тыс", "млн", "kk"...), которые
        могут стоять между числом и названием валюты: "100к USD",
        "USD 5 млн". Ищутся только строго рядом с уже найденной валютой,
        поэтому короткие токены вроде "k"/"m" не дают ложных срабатываний
        на обычном тексте без валют поблизости."""

        ordered = sorted(MULTIPLIERS, key=len, reverse=True)
        body = "|".join(re.escape(token) for token in ordered)

        # множитель, прилегающий к правому краю строки (перед валютой)
        trailing = re.compile(
            rf"(?<![A-Za-zА-Яа-я])(?:{body})(?![A-Za-zА-Яа-я])\s*$",
            re.IGNORECASE,
        )
        # множитель, прилегающий к левому краю строки (сразу после числа)
        leading = re.compile(
            rf"^\s*(?:{body})(?![A-Za-zА-Яа-я])",
            re.IGNORECASE,
        )

        return trailing, leading

    # =============================================================
    # ПРОВЕРКА ЧАТА
    # =============================================================

    @property
    def allowed_chats(self) -> set:
        raw = self.config["AllowedChats"] or ""

        if raw != self._allowed_raw:
            chats = set()

            for token in raw.split():
                try:
                    chats.add(int(token))
                except ValueError:
                    logger.warning("Некорректный ID чата в конфиге: %r", token)

            self._allowed_raw = raw
            self._allowed_cache = chats

        return set(self._allowed_cache)  # копия: вызывающие код её меняют

    @property
    def target_currencies(self) -> List[str]:
        raw = (self.config["TargetCurrencies"] or "").upper()

        if raw != self._targets_raw:
            codes: List[str] = []

            for token in re.split(r"[\s,]+", raw.strip()):
                if token and token in CURRENCY_ALIASES and token not in codes:
                    codes.append(token)

            self._targets_raw = raw
            self._targets_cache = codes or DEFAULT_TARGET_CURRENCIES.split()

        return list(self._targets_cache)

    def is_allowed_chat(self, message) -> bool:
        if message.chat.type == "private" and self._cfg_bool("AllowPrivate"):
            return True

        try:
            chat_id = utils.get_chat_id(message)
        except Exception:
            chat_id = getattr(message, "chat_id", None)

        if chat_id is None:
            return False

        try:
            return int(chat_id) in self.allowed_chats
        except (ValueError, TypeError):
            return False

    # =============================================================
    # ПОЛУЧЕНИЕ КУРСОВ
    # =============================================================

    def _db_get(self, key: str, default=None):
        db = getattr(self, "db", None)
        if db is None:
            return default
        try:
            return db.get(key, default)
        except Exception:
            return default

    def _db_set(self, key: str, value) -> None:
        db = getattr(self, "db", None)
        if db is None:
            return
        try:
            db.set(key, value)
        except Exception:
            logger.exception("Не удалось сохранить %s в базу модуля", key)

    # =============================================================
    # ОПОВЕЩЕНИЯ ПО КУРСУ (/curalert)
    # =============================================================

    def _load_alerts(self) -> List[dict]:
        data = self._db_get("alerts")
        return list(data) if isinstance(data, list) else []

    def _save_alerts(self, alerts: List[dict]) -> None:
        self._db_set("alerts", alerts)

    def _parse_alert_args(
        self, args: str
    ) -> Optional[Tuple[str, str, str, float]]:
        """'/curalert USD RUB > 100' → ('USD', 'RUB', '>', 100.0)."""

        match = re.match(r"^(.*?)([<>])\s*([\d.,\s]+)$", args.strip())
        if not match:
            return None

        pair_part, op, value_part = match.groups()

        codes: List[str] = []
        for token in re.split(r"\s+", pair_part.strip()):
            token = token.strip(".,!?;:()").lower()
            code = self._alias_map.get(token)
            if code and code not in codes:
                codes.append(code)

        if len(codes) < 2:
            return None

        value = self._parse_amount(value_part.strip())
        if value is None or value <= 0:
            return None

        return codes[0], codes[1], op, value

    async def _check_alerts(self) -> None:
        alerts = self._load_alerts()
        if not alerts:
            return

        rates = await self.get_rates()
        if not rates:
            return

        client = self._client
        remaining = []

        for alert in alerts:
            source = alert.get("source")
            target = alert.get("target")
            op = alert.get("op")
            value = alert.get("value")
            chat_id = alert.get("chat_id")

            if not all([source, target, op, isinstance(value, (int, float)), chat_id]):
                continue  # битая запись — просто выкидываем

            if source not in rates or target not in rates:
                remaining.append(alert)
                continue

            current = self.convert_value(1, source, target, rates)

            if current is None:
                remaining.append(alert)
                continue

            hit = (op == ">" and current > value) or (op == "<" and current < value)

            if not hit:
                remaining.append(alert)
                continue

            # сработавшее оповещение — одноразовое, удаляем и уведомляем
            if client is not None:
                flag_s, _sym_s = CURRENCY_DISPLAY.get(source, ("💱", source))
                flag_t, _sym_t = CURRENCY_DISPLAY.get(target, ("💱", target))
                direction = "выше" if op == ">" else "ниже"

                text = (
                    f"🔔 Курс 1 {flag_s} {source} стал {direction} "
                    f"{self.format_number(value)} {target}!\n"
                    f"Сейчас: 1 {flag_s} {source} = "
                    f"{self.format_number(current)} {flag_t} {target}"
                )

                try:
                    await client.send_message(chat_id, text)
                except Exception:
                    logger.exception("Не удалось отправить оповещение по курсу")

        if len(remaining) != len(alerts):
            self._save_alerts(remaining)

    async def on_load(self):
        """Вызывается при старте бота. Поднимаем курсы из кеша на
        диске, чтобы после перезапуска бота не остаться совсем без
        данных, пока не придёт первый успешный ответ от API. Заодно
        запускаем фоновую проверку оповещений по курсу (/curalert)."""

        cached = self._db_get("rates_cache")

        if isinstance(cached, dict):
            rates = cached.get("rates")
            ts = cached.get("time")

            if isinstance(rates, dict) and isinstance(ts, (int, float)):
                self._rates = {k: float(v) for k, v in rates.items()}
                self._rates_time = float(ts)

        self._client = self.bot
        self._remove_metals_from_targets()

        if self._alert_task is None or self._alert_task.done():
            self._alert_task = asyncio.ensure_future(self._alert_loop())

    def _remove_metals_from_targets(self) -> None:
        """Чистит XAU/XAG/XPT/XPD из сохранённого TargetCurrencies (они
        могли попасть туда в прошлой версии модуля)."""

        try:
            tokens = [
                c for c in re.split(r"[\s,]+", (self.config["TargetCurrencies"] or "").upper())
                if c
            ]
            cleaned = [c for c in tokens if c not in ("XAU", "XAG", "XPT", "XPD")]

            if cleaned and cleaned != tokens:
                self.config["TargetCurrencies"] = " ".join(cleaned)
        except Exception:
            logger.exception("Не удалось почистить TargetCurrencies")

    async def on_unload(self):
        if self._alert_task is not None:
            self._alert_task.cancel()

        for task in list(self._bg_tasks):
            task.cancel()

        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception:
                pass

    async def _alert_loop(self):
        while True:
            try:
                interval = int(self.config["AlertCheckInterval"])
            except Exception:
                interval = DEFAULT_ALERT_INTERVAL

            try:
                await asyncio.sleep(max(60, interval))
                await self._check_alerts()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Ошибка при проверке оповещений по курсу")

    async def get_rates(self) -> Optional[Dict[str, float]]:
        now = time.time()
        cache_ttl = int(self.config["CacheTime"])

        if self._rates is not None and now - self._rates_time < cache_ttl:
            return self._rates

        # Лок нужен, чтобы при одновременных запросах (команда + вотчер)
        # не улетало несколько параллельных запросов к API за раз.
        async with self._rates_lock:
            now = time.time()

            if self._rates is not None and now - self._rates_time < cache_ttl:
                return self._rates

            rates = await self._fetch_rates()

            if rates is None:
                return self._rates  # отдаём протухший кеш лучше, чем ничего

            self._rates = rates
            self._rates_time = now
            self._db_set("rates_cache", {"rates": rates, "time": now})

            return rates

    async def _get_session(self) -> "aiohttp.ClientSession":
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                headers=REQUEST_HEADERS,
            )

        return self._session

    async def _fetch_rates(self) -> Optional[Dict[str, float]]:
        """Собирает курсы из нескольких источников. Основной (Frankfurter/ECB)
        покрывает не все валюты, поэтому недостающие добираем из резервных —
        все курсы привязаны к EUR, так что их можно смешивать."""

        sources = (
            (RATES_URL, self._parse_frankfurter),
            (BACKUP_RATES_URL, self._parse_backup),
            (BACKUP_RATES_URL_2, self._parse_backup),
            (ER_API_URL, self._parse_er_api),
        )

        wanted = set(CURRENCY_DISPLAY) | REQUIRED_CURRENCIES | set(self.target_currencies)
        merged: Dict[str, float] = {}

        for index, (url, parser) in enumerate(sources):
            rates = await self._fetch_from(url, parser)

            if not rates:
                if index == 0:
                    logger.warning("Основной API курсов недоступен, пробуем резервные")
                continue

            for code, rate in rates.items():
                merged.setdefault(code, rate)

            if wanted.issubset(merged):
                break

        if not REQUIRED_CURRENCIES.issubset(merged):
            logger.warning("Ни один API курсов не вернул все нужные валюты")
            return None

        return merged

    async def _fetch_from(self, url: str, parser) -> Optional[Dict[str, float]]:
        try:
            session = await self._get_session()

            async with session.get(url) as response:
                if response.status != 200:
                    logger.warning(
                        "API курсов (%s) вернул статус %s", url, response.status
                    )
                    return None

                data = await response.json(content_type=None)

        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Не удалось получить курсы валют с %s: %s", url, exc)
            return None
        except Exception:
            logger.exception("Неожиданная ошибка при запросе %s", url)
            return None

        try:
            rates = parser(data)
        except Exception:
            logger.exception("Не удалось разобрать ответ %s", url)
            return None

        # выкидываем мусор: нули, отрицательные, NaN/inf
        return {
            code: rate
            for code, rate in (rates or {}).items()
            if isinstance(rate, (int, float)) and math.isfinite(rate) and rate > 0
        } or None

    @staticmethod
    def _parse_er_api(data) -> Dict[str, float]:
        """Второй резерв: open.er-api.com (без ключа, есть RUB/KZT/BYN/UZS...)."""

        if not isinstance(data, dict) or data.get("result") != "success":
            return {}

        inner = data.get("rates")
        if not isinstance(inner, dict):
            return {}

        rates: Dict[str, float] = {"EUR": 1.0}

        for code, rate in inner.items():
            try:
                rates[str(code).upper()] = float(rate)
            except (ValueError, TypeError):
                continue

        return rates

    @staticmethod
    def _parse_frankfurter(data) -> Dict[str, float]:
        rates: Dict[str, float] = {"EUR": 1.0}

        if isinstance(data, list):
            entries = (
                (item.get("quote"), item.get("rate"))
                for item in data
                if isinstance(item, dict)
            )
        elif isinstance(data, dict):
            entries = data.get("rates", {}).items()
        else:
            entries = []

        for code, rate in entries:
            if not code or rate is None:
                continue
            try:
                rates[str(code).upper()] = float(rate)
            except (ValueError, TypeError):
                continue

        return rates

    @staticmethod
    def _parse_backup(data) -> Dict[str, float]:
        """Резервный источник: fawazahmed0/currency-api (без ключа, шире
        покрытие валют, чем у ECB/Frankfurter)."""

        if not isinstance(data, dict):
            return {}

        inner = data.get("eur")
        if not isinstance(inner, dict):
            return {}

        rates: Dict[str, float] = {"EUR": 1.0}

        for code, rate in inner.items():
            try:
                rates[str(code).upper()] = float(rate)
            except (ValueError, TypeError):
                continue

        return rates

    # =============================================================
    # ПОИСК ВАЛЮТ В ТЕКСТЕ
    # =============================================================

    def _find_forward_target(
        self, text: str, end: int, exclude_currency: str
    ) -> Optional[str]:
        """Ищет валюту-цель сразу после суммы: 'в шведские кроны' в
        '500 рублей в шведские кроны'. Так конвертация работает даже для
        валют, которых нет в основном списке (TargetCurrencies). Не
        заходит за пределы текущей строки, чтобы не цеплять валюту со
        следующей строки сообщения."""

        line_end = text.find("\n", end)
        limit = line_end if line_end != -1 else len(text)
        window = text[end:min(end + CONTEXT_WINDOW, limit)]

        alias_match = self._alias_pattern.search(window)
        symbol_match = self._symbol_pattern.search(window)

        candidates = []

        if alias_match:
            code = self._alias_map.get(alias_match.group(0).lower())
            if code:
                candidates.append((alias_match.start(), code))

        if symbol_match:
            code = SYMBOL_CURRENCIES.get(symbol_match.group(0))
            if code:
                candidates.append((symbol_match.start(), code))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0])
        pos, code = candidates[0]

        if code == exclude_currency:
            return None

        # если перед найденной валютой уже есть своё число — это отдельная
        # сумма ("100 USD и 50 EUR"), а не целевая валюта
        if NUMBER_BEFORE_RE.search(window[:pos]):
            return None

        return code

    def _scan(
        self, text: str
    ) -> List[Tuple[float, str, int, Optional[str], int]]:
        """Возвращает [(сумма, валюта, начало, цель|None, конец)] —
        начало/конец нужны калькулятору, чтобы знать, где в тексте стоит
        сумма."""

        text = text.translate(SPACE_TRANS)[:MAX_SCAN_LENGTH]

        # без цифр суммы быть не может — самый частый случай в обычном чате
        if not any(ch.isdigit() for ch in text):
            return []

        results: List[Tuple[float, str, int, Optional[str], int]] = []

        def add_result(
            amount: Optional[float],
            currency: str,
            start: int,
            target: Optional[str],
            end: int,
        ):
            if amount is None or not (0 < amount <= MAX_AMOUNT):
                return

            for i, (old_amount, old_currency, old_start, old_target, old_end) in enumerate(results):
                if (
                    old_amount == amount
                    and old_currency == currency
                    and abs(old_start - start) < DEDUP_DISTANCE
                ):
                    if target and not old_target:
                        results[i] = (old_amount, old_currency, old_start, target, old_end)
                    return

            results.append((amount, currency, start, target, end))

        def number_before(pos: int) -> Tuple[Optional[float], int]:
            """Число перед позицией pos, например '100 ' или '100к ' перед
            'USD'. Не заходит за начало текущей строки — иначе число с
            предыдущей строки могло бы приклеиться к чужой валюте."""

            line_start = text.rfind("\n", 0, pos)
            floor = line_start + 1 if line_start != -1 else 0

            multiplier = 1.0
            window_end = pos

            trail_start = max(floor, pos - MULT_LOOKUP_WINDOW)
            trail = text[trail_start:pos]
            mult_match = self._mult_trailing_re.search(trail)

            if mult_match:
                token = mult_match.group(0).strip().lower()
                multiplier = MULTIPLIERS.get(token, 1.0)
                window_end = pos - (len(trail) - mult_match.start())

            base = max(floor, window_end - CONTEXT_WINDOW)
            before = text[base:window_end]
            matches = list(NUMBER_BEFORE_RE.finditer(before))

            if not matches:
                return None, pos

            match = matches[-1]
            amount = self._parse_amount(match.group(1))

            if amount is None:
                return None, pos

            return amount * multiplier, base + match.start()

        def number_after(pos: int) -> Tuple[Optional[float], int]:
            """Число после позиции pos, например 'USD ' и потом '100' или
            '5 млн'. Не заходит за конец текущей строки. Возвращает
            (сумма, позиция_конца_числа)."""

            line_end = text.find("\n", pos)
            ceiling = line_end if line_end != -1 else len(text)

            after = text[pos:min(pos + CONTEXT_WINDOW, ceiling)]
            match = NUMBER_AFTER_RE.match(after)

            if not match:
                return None, pos

            amount = self._parse_amount(match.group(1))

            if amount is None:
                return None, pos

            end = pos + match.end()
            remainder = after[match.end():]
            mult_match = self._mult_leading_re.match(remainder)

            if mult_match:
                token = mult_match.group(0).strip().lower()
                amount *= MULTIPLIERS.get(token, 1.0)
                end += mult_match.end()

            return amount, end

        def merge_compound(
            currency: str,
            raw_amount: float,
            factor: float,
            num_start: int,
            new_end: int,
        ) -> bool:
            """'5 долларов 50 центов' → одна сумма 5.5 USD. Если прямо перед
            числом стоит основная валюта той же страны — добавляем подвалюту
            к уже найденной сумме и убираем ложное '50 USD', которое
            получилось бы от 'долларов 50'."""

            line_start = text.rfind("\n", 0, num_start)
            floor = line_start + 1 if line_start != -1 else 0
            prefix_offset = max(floor, num_start - 25)
            prefix = text[prefix_offset:num_start]

            last = None
            for m in self._alias_pattern.finditer(prefix):
                last = m

            if last is None:
                return False

            if not re.fullmatch(r"\s*(?:и\s+|and\s+)?", prefix[last.end():]):
                return False

            main_alias = last.group(0).lower()

            if (
                self._alias_map.get(main_alias) != currency
                or main_alias in self._alias_factor
            ):
                return False

            main_pos = prefix_offset + last.start()

            main_idx = None
            for i, item in enumerate(results):
                if item[1] == currency and item[2] < main_pos:
                    main_idx = i

            if main_idx is None:
                return False

            # убрать ложную сумму "<основная валюта> 50"
            for i in range(len(results) - 1, -1, -1):
                item = results[i]
                if (
                    item[1] == currency
                    and item[2] == main_pos
                    and abs(item[0] - raw_amount) < 1e-9
                ):
                    del results[i]
                    if i < main_idx:
                        main_idx -= 1
                    break

            old_amount, old_currency, old_start, old_target, _old_end = results[main_idx]
            results[main_idx] = (
                old_amount + raw_amount * factor,
                old_currency,
                old_start,
                old_target,
                new_end,
            )
            return True

        # --- Текстовые алиасы: "100 долларов", "USD 100", "50 центов" ---
        alias_spans: List[Tuple[int, int]] = []

        for match in self._alias_pattern.finditer(text):
            alias_spans.append((match.start(), match.end()))
            token = match.group(0).lower()
            currency = self._alias_map.get(token)

            if not currency:
                continue

            factor = self._alias_factor.get(token, 1.0)

            amount, start = number_before(match.start())
            if amount is not None:
                if (
                    token in SUBUNIT_ALIASES
                    and merge_compound(currency, amount, factor, start, match.end())
                ):
                    continue

                target = self._find_forward_target(text, match.end(), currency)
                add_result(amount * factor, currency, start, target, match.end())

            amount, end = number_after(match.end())
            if amount is not None:
                add_result(amount * factor, currency, match.start(), None, end)

        # --- Символы: "$100", "100$", "50¢" ---
        for match in self._symbol_pattern.finditer(text):
            # "$" внутри "A$", "R$", "NZ$" — часть другого алиаса, не доллар
            if any(lo <= match.start() < hi for lo, hi in alias_spans):
                continue

            symbol = match.group(0)
            currency = SYMBOL_CURRENCIES[symbol]
            factor = SYMBOL_FACTORS.get(symbol, 1.0)

            amount, end = number_after(match.end())
            if amount is not None:
                add_result(amount * factor, currency, match.start(), None, end)

            amount, start = number_before(match.start())
            if amount is not None:
                target = self._find_forward_target(text, match.end(), currency)
                add_result(amount * factor, currency, start, target, match.end())

        results.sort(key=lambda item: item[2])
        return results

    @staticmethod
    def _parse_amount(raw: str) -> Optional[float]:
        """Разбирает число с учётом группировки тысяч: '1.200.000' и
        '1,200,000' → 1200000; '1.200,50' и '1,200.50' → 1200.5;
        '1 200 000' (пробелы) → 1200000; обычные '100.50' / '100,50' —
        как раньше, простой разделитель."""

        raw = raw.strip()

        try:
            if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", raw):
                whole, _, frac = raw.partition(",")
                whole = whole.replace(".", "")
                return float(f"{whole}.{frac}" if frac else whole)

            if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
                whole, _, frac = raw.partition(".")
                whole = whole.replace(",", "")
                return float(f"{whole}.{frac}" if frac else whole)

            if re.fullmatch(r"\d{1,3}(?: \d{3})+(?:[.,]\d+)?", raw):
                groups = raw.split(" ")
                last = groups[-1]
                frac = ""

                for sep in (",", "."):
                    if sep in last:
                        last, _, frac = last.partition(sep)
                        break

                whole = "".join(groups[:-1]) + last
                return float(f"{whole}.{frac}" if frac else whole)

            return float(raw.replace(",", "."))
        except ValueError:
            return None

    def find_all_conversions(self, text: str) -> List[Tuple[float, str]]:
        """Простой список (сумма, валюта) — для команды /cur и т.п."""
        return [(item[0], item[1]) for item in self._scan(text)]

    def find_conversions_with_targets(
        self, text: str
    ) -> List[Tuple[float, str, Optional[str]]]:
        """Список (сумма, валюта, целевая_валюта_или_None) — используется
        вотчером, чтобы понимать фразы вида '500 рублей в шведские кроны'."""
        return [(item[0], item[1], item[3]) for item in self._scan(text)]

    # =============================================================
    # ФОРМАТИРОВАНИЕ И КОНВЕРТАЦИЯ
    # =============================================================

    def _cfg_bool(self, key: str) -> bool:
        try:
            return bool(self.config[key])
        except Exception:
            return False

    def _sep(self) -> str:
        try:
            return "," if self.config["DecimalSeparator"] == "," else "."
        except Exception:
            return "."

    def format_number(
        self, value: float, code: Optional[str] = None, precise: bool = False
    ) -> str:
        """Число для вывода: разряды неразрывным пробелом, умная точность
        (без копеек у JPY/KZT/UZS..., без дроби у сумм от 100 000, значащие
        цифры у очень маленьких значений), настраиваемый разделитель."""

        abs_value = abs(value)

        if abs_value == 0:
            return "0"

        if precise and abs_value < 100:
            # курс за единицу: 4 значащие цифры (0.0108, 1.081, 92.59)
            decimals = max(2, min(12, 3 - math.floor(math.log10(abs_value))))
            result = f"{value:,.{decimals}f}"
        elif code in NO_DECIMAL_CURRENCIES and abs_value >= 10:
            result = f"{value:,.0f}"
        elif abs_value >= 100_000:
            result = f"{value:,.0f}"
        elif abs_value >= 0.01:
            result = f"{value:,.2f}"
        else:
            # очень маленькое число (UZS → USD и т.п.): двух знаков мало,
            # показываем три значащие цифры
            decimals = min(12, -math.floor(math.log10(abs_value)) + 2)
            result = f"{value:.{decimals}f}"

        if "." in result:
            result = result.rstrip("0").rstrip(".")

        int_part, dot, frac = result.partition(".")
        int_part = int_part.replace(",", THIN_SPACE)

        return int_part + (self._sep() + frac if dot else "")

    @staticmethod
    def convert_value(
        amount: float,
        source: str,
        target: str,
        rates: Dict[str, float],
    ) -> Optional[float]:
        if source == target:
            return amount

        if source not in rates or target not in rates:
            return None

        amount_eur = amount / rates[source]
        return amount_eur * rates[target]

    @staticmethod
    def _display(code: str) -> Tuple[str, str]:
        return CURRENCY_DISPLAY.get(code, ("💱", code))

    def _label(self, amount: float, code: str, precise: bool = False) -> str:
        """🇺🇸 <b>100</b> $ <i>USD</i> — флаг, сумма, символ и код валюты."""

        flag, symbol = self._display(code)
        number = self.format_number(amount, code, precise)
        sym = "" if symbol == code else f" {symbol}"

        return f"{flag} <b>{number}</b>{sym} <i>{code}</i>"

    def make_result(
        self,
        amount: float,
        source: str,
        rates: Dict[str, float],
        targets: Optional[List[str]] = None,
        rate_line: Optional[bool] = None,
    ) -> str:
        """Блок конвертации:

            💱 🇺🇸 100 $ USD
            ├ 🇷🇺 9 500 ₽ RUB
            └ 🇰🇿 50 000 ₸ KZT

        targets=None — все валюты из TargetCurrencies. Если цель одна, под
        блоком показывается курс (📈 1 USD = 95 RUB). Пустая строка, если
        конвертировать некуда."""

        codes = [t for t in (targets or self.target_currencies) if t != source]
        rows: List[Tuple[str, float]] = []

        for code in codes:
            converted = self.convert_value(amount, source, code, rates)

            if converted is not None:
                rows.append((code, converted))

        if not rows:
            return ""

        lines = [f"💱 {self._label(amount, source)}"]

        for index, (code, converted) in enumerate(rows):
            branch = "└" if index == len(rows) - 1 else "├"
            lines.append(f"{branch} {self._label(converted, code, amount == 1)}")

        show_rate = self._cfg_bool("ShowRateLine") if rate_line is None else rate_line

        if show_rate and len(rows) == 1:
            code = rows[0][0]
            unit = self.convert_value(1, source, code, rates)

            if unit is not None:
                lines.append(
                    f"📈 1 {source} = {self.format_number(unit, code, True)} {code}"
                )

        return "\n".join(lines)

    def _rate_footer(self) -> str:
        if not self._rates_time or not self._cfg_bool("ShowRateTime"):
            return ""

        stamp = datetime.fromtimestamp(self._rates_time).strftime("%d.%m %H:%M")
        return f"🕒 <i>Курс на {stamp}</i>"

    def _footer_suffix(self) -> str:
        footer = self._rate_footer()
        return f"\n\n{footer}" if footer else ""

    def _extract_explicit_target(self, args: str, sources: set) -> Optional[str]:
        """Ищет явно указанную целевую валюту в конце команды, например
        '/cur 100 USD RUB' или '/cur 100 usd в рублях' → 'RUB'."""

        tokens = [t for t in re.split(r"\s+", args.strip()) if t]
        if len(tokens) < 2:
            return None

        last = tokens[-1].strip(".,!?;:()").lower()
        code = self._alias_map.get(last)

        if code and code not in sources:
            return code

        return None

    def _extract_bare_pair(self, args: str) -> Optional[Tuple[str, str]]:
        """'/cur USD RUB' / '/cur usd в рублях' без суммы → курс 1 к 1.
        Срабатывает, только если в аргументах вообще нет цифр — иначе это
        обычная конвертация суммы."""

        if re.search(r"\d", args):
            return None

        codes: List[str] = []

        for token in re.split(r"\s+", args.strip()):
            token = token.strip(".,!?;:()").lower()
            code = self._alias_map.get(token)

            if code and code not in codes:
                codes.append(code)

        if len(codes) >= 2:
            return codes[0], codes[-1]

        return None

    def _detect_bare_pair_in_text(self, text: str) -> Optional[Tuple[str, str]]:
        """То же самое, но для свободного текста в чате (не команды),
        например 'USD RUB' или 'какой курс доллара к рублю'. Чтобы не
        реагировать на случайные два слова в обычном разговоре, срабатывает
        только если в сообщении нет цифр И либо оно короткое (≤5 слов —
        похоже на явный запрос), либо содержит слово 'курс'/'rate'."""

        if re.search(r"\d", text):
            return None

        tokens = [t for t in re.split(r"\s+", text.strip()) if t]
        if not tokens:
            return None

        is_short = len(tokens) <= 5
        has_keyword = bool(RATE_KEYWORD_RE.search(text))

        if not is_short and not has_keyword:
            return None

        matches = []

        for m in self._alias_pattern.finditer(text):
            code = self._alias_map.get(m.group(0).lower())
            if code:
                matches.append((m.start(), code))

        for m in self._symbol_pattern.finditer(text):
            code = SYMBOL_CURRENCIES.get(m.group(0))
            if code:
                matches.append((m.start(), code))

        matches.sort(key=lambda item: item[0])

        codes: List[str] = []
        for _, code in matches:
            if code not in codes:
                codes.append(code)

        if len(codes) >= 2:
            return codes[0], codes[1]

        return None

    def _format_bare_pair(
        self, source: str, target: str, rates: Dict[str, float]
    ) -> Optional[str]:
        """Курс пары без суммы, в обе стороны:

            💱 🇺🇸 1 $ USD
            └ 🇷🇺 95 ₽ RUB
            💱 🇷🇺 1 ₽ RUB
            └ 🇺🇸 0.0105 $ USD"""

        if source not in rates or target not in rates:
            return None

        forward = self.make_result(1, source, rates, [target], rate_line=False)
        backward = self.make_result(1, target, rates, [source], rate_line=False)

        if not forward or not backward:
            return None

        return forward + "\n" + backward

    # =============================================================
    # КАЛЬКУЛЯТОР: "50 рублей - 50 долларов", "2+2*3", "15% от 200 USD"
    # =============================================================

    @staticmethod
    def _format_plain(value: float) -> str:
        """Число без валюты: до 8 знаков после запятой, тысячи через пробел."""

        if value == int(value) and abs(value) < 1e15:
            return f"{int(value):,}".replace(",", " ")

        result = f"{value:,.8f}".replace(",", " ").rstrip("0").rstrip(".")
        return result or "0"

    def _tokenize_plain(self, text: str, lo: int, hi: int) -> Optional[list]:
        """Режет кусок текста без валют на числа/операторы/скобки.
        Любой посторонний символ (слово, точка и т.п.) → None."""

        tokens: list = []
        pos = lo

        while pos < hi:
            m = EXPR_TOKEN_RE.match(text, pos, hi)
            if not m:
                return None

            kind = m.lastgroup

            if kind == "num":
                value = self._parse_amount(m.group(0))
                if value is None:
                    return None
                tokens.append(["num", value, False])
            elif kind == "pct":
                if not tokens or tokens[-1][0] != "num" or tokens[-1][2]:
                    return None
                tokens[-1][2] = True
            elif kind == "op":
                before = m.start() == 0 or text[m.start() - 1].isspace()
                after = m.end() >= len(text) or text[m.end()].isspace()
                tokens.append(["op", EXPR_OPS[m.group(0)], before, after])
            elif kind == "mul":
                tokens.append(["op", "*", True, True])
            elif kind == "of":
                # "15% от 200 USD" — «от» работает только после процента
                if not tokens or tokens[-1][0] != "num" or not tokens[-1][2]:
                    return None
                tokens.append(["op", "*", True, True])
            elif kind == "par":
                tokens.append(["lp"] if m.group(0) == "(" else ["rp"])

            pos = m.end()

        return tokens

    @staticmethod
    def _parse_tokens(tokens: list, strict: bool):
        """Разбор в дерево с приоритетами. Возвращает (дерево, число_операций)
        или None, если это не выражение целиком."""

        pos = 0
        ops = 0

        class Bad(Exception):
            pass

        def peek():
            return tokens[pos] if pos < len(tokens) else None

        def is_op(tok, chars):
            return tok is not None and tok[0] == "op" and tok[1] in chars

        def expr():
            nonlocal pos, ops
            node = term()
            while is_op(peek(), "+-"):
                tok = peek()
                # "50-100 USD" — диапазон, а не вычитание: минус должен
                # быть окружён пробелами
                if tok[1] == "-" and strict and not (tok[2] and tok[3]):
                    raise Bad
                pos += 1
                node = ("bin", tok[1], node, term())
                ops += 1
            return node

        def term():
            nonlocal pos, ops
            node = power()
            while is_op(peek(), "*/"):
                tok = peek()
                pos += 1
                node = ("bin", tok[1], node, power())
                ops += 1
            return node

        def power():
            nonlocal pos, ops
            base = unary()
            if is_op(peek(), "^"):
                pos += 1
                node = ("bin", "^", base, power())
                ops += 1
                return node
            return base

        def unary():
            nonlocal pos
            tok = peek()
            if is_op(tok, "+-"):
                pos += 1
                inner = unary()
                return ("neg", inner) if tok[1] == "-" else inner
            return atom()

        def atom():
            nonlocal pos
            tok = peek()
            if tok is None:
                raise Bad
            if tok[0] == "num":
                pos += 1
                return ("num", tok[1], tok[2])
            if tok[0] == "lp":
                pos += 1
                node = expr()
                if peek() is None or peek()[0] != "rp":
                    raise Bad
                pos += 1
                return node
            raise Bad

        try:
            tree = expr()
        except (Bad, RecursionError):
            return None

        if pos != len(tokens) or ops == 0:
            return None

        return tree, ops

    def _detect_expression(self, text: str, strict: bool = True):
        """Сообщение целиком должно быть арифметическим выражением
        ("2+2*3", "(5+3)/2", "15% от 200", "сколько будет 10 - 4?").
        Валюты и слова внутри → None. Возвращает {'tree', 'tokens'}."""

        text = text.translate(SPACE_TRANS)
        prefix = EXPR_PREFIX_RE.match(text)
        lo = prefix.end() if prefix else 0
        hi = EXPR_SUFFIX_RE.search(text, lo).start()

        if hi <= lo or hi - lo > 300:
            return None

        tokens = self._tokenize_plain(text, lo, hi)

        if tokens is None or len(tokens) < 3 or len(tokens) > MAX_EXPR_TOKENS:
            return None

        parsed = self._parse_tokens(tokens, strict)
        if parsed is None:
            return None

        return {"tree": parsed[0], "tokens": tokens}

    def _pretty_expression(self, tokens: list) -> str:
        parts: List[str] = []
        sym = {"*": "×", "/": "÷", "-": "−"}

        for tok in tokens:
            kind = tok[0]

            if kind == "num":
                parts.append(self._format_plain(tok[1]) + ("%" if tok[2] else ""))
            elif kind == "op":
                parts.append(sym.get(tok[1], tok[1]))
            elif kind == "lp":
                parts.append("(")
            else:
                parts.append(")")

        out = " ".join(parts)
        return out.replace("( ", "(").replace(" )", ")")

    def _calc_eval(self, node):
        """→ (значение, это_процент)."""

        kind = node[0]

        if kind == "num":
            return node[1], node[2]
        if kind == "neg":
            value, pct = self._calc_eval(node[1])
            return -value, pct

        op = node[1]
        a_val, a_pct = self._calc_eval(node[2])
        b_val, b_pct = self._calc_eval(node[3])

        if op in "+-":
            sign = 1 if op == "+" else -1

            if b_pct and not a_pct:
                return a_val * (1 + sign * b_val / 100), False
            if a_pct and b_pct:
                return a_val + sign * b_val, True
            if a_pct:
                raise CalcError("процент нужно писать справа: 100 - 15%")

            return a_val + sign * b_val, False

        a_num = a_val / 100 if a_pct else a_val
        b_num = b_val / 100 if b_pct else b_val

        if op == "*":
            return a_num * b_num, False

        if op == "/":
            if b_num == 0:
                raise CalcError("деление на ноль")
            return a_num / b_num, False

        if op == "^":
            if abs(b_num) > 100:
                raise CalcError("слишком большая степень")
            try:
                result = a_num ** b_num
            except (OverflowError, ZeroDivisionError, ValueError):
                raise CalcError("не удалось посчитать степень")
            if isinstance(result, complex):
                raise CalcError("результат не вещественное число")
            return result, False

        raise CalcError("неизвестная операция")

    def _render_expression(self, expr: dict, report_errors: bool) -> Optional[str]:
        try:
            value, pct = self._calc_eval(expr["tree"])

            if abs(value) > 1e15:
                raise CalcError("слишком большое число")
        except (CalcError, OverflowError, ZeroDivisionError) as exc:
            return f"❌ Не получилось посчитать: {exc}" if report_errors else None

        pretty = self._pretty_expression(expr["tokens"])
        shown = self._format_plain(value) + ("%" if pct else "")

        return f"🧮 {pretty} = {shown}"

    # =============================================================
    # .CUR
    # =============================================================

    @command(
        doc=(
            "/cur <сумма> <валюта> [целевая валюта] — конвертировать валюту\n"
            "Понимает множители: /cur 100к USD, /cur 1.5 млн рублей\n"
            "Можно указать одну целевую валюту: /cur 100 USD RUB\n"
            "Курс без суммы: /cur USD RUB\n"
            "Без аргументов, ответом на сообщение — конвертирует суммы из него"
        )
    )
    async def curcmd(self, message):
        args = utils.get_args_raw(message)

        if not args:
            reply = message.reply_to_message
            reply_text = utils.text_of(reply) if reply else None

            if reply_text:
                args = reply_text
            else:
                await utils.answer(
                    message,
                    "❌ Пример:\n<code>/cur 100 USD</code>\n"
                    "Либо ответьте этой командой на сообщение с суммой.",
                )
                return

        conversions = self.find_all_conversions(args)

        if not conversions:
            pair = self._extract_bare_pair(args)

            if not pair:
                await utils.answer(
                    message, "❌ Не удалось определить сумму и валюту."
                )
                return

            rates = await self.get_rates()

            if not rates:
                await utils.answer(message, "❌ API валют недоступен.")
                return

            source, target = pair
            missing = [c for c in (source, target) if c not in rates]

            if missing:
                await utils.answer(
                    message, f"❌ Валюта {', '.join(missing)} недоступна в API."
                )
                return

            block = self._format_bare_pair(source, target, rates)

            if not block:
                await utils.answer(message, "❌ Не удалось посчитать курс.")
                return

            await utils.answer(message, block + self._footer_suffix())
            return

        rates = await self.get_rates()

        if not rates:
            await utils.answer(message, "❌ API валют недоступен.")
            return

        sources = {currency for _, currency in conversions}
        target = self._extract_explicit_target(args, sources)

        if target and target not in rates:
            await utils.answer(message, f"❌ Валюта {target} сейчас недоступна в API.")
            return

        output = []

        for amount, currency in conversions:
            if currency not in rates:
                continue

            block = self.make_result(
                amount, currency, rates, [target] if target else None
            )

            if block:
                output.append(block)

        if not output:
            await utils.answer(message, "❌ Эти валюты сейчас недоступны в API.")
            return

        await utils.answer(message, "\n\n".join(output) + self._footer_suffix())

    # =============================================================
    # .CALC
    # =============================================================

    @command(
        doc=(
            "/calc <выражение> — калькулятор\n"
            "Примеры: /calc 2+2*3 | /calc (5+3)/2 | /calc 2^10 | "
            "/calc 15% от 200 | /calc 1000 - 15%"
        )
    )
    async def calccmd(self, message):
        args = utils.get_args_raw(message)

        if not args:
            reply = message.reply_to_message
            args = utils.text_of(reply) if reply else None

        if not args:
            await utils.answer(
                message,
                "❌ Пример:\n<code>/calc 2+2*3</code>\n"
                "<code>/calc 15% от 200</code>",
            )
            return

        expr = self._detect_expression(args, strict=False)

        if not expr:
            await utils.answer(message, "❌ Не понял выражение.")
            return

        await utils.answer(
            message, self._render_expression(expr, report_errors=True)
        )

    # =============================================================
    # .CURID
    # =============================================================

    @command(doc="/curid — показать ID текущего чата")
    async def curidcmd(self, message):
        try:
            chat_id = utils.get_chat_id(message)
        except Exception:
            chat_id = getattr(message, "chat_id", None)

        if chat_id is None:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        marker = "✅ включена" if self.is_allowed_chat(message) else "➖ выключена"

        await utils.answer(
            message,
            f"🆔 ID текущего чата:\n<code>{chat_id}</code>\n"
            f"Автоконвертация: {marker}",
        )

    # =============================================================
    # .CURALLOW / .CURDISALLOW / .CURCHATS
    # =============================================================

    @command(access="chat_admin", doc="/curallow — включить автоконвертацию в этом чате")
    async def curallowcmd(self, message):
        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        chats = self.allowed_chats

        if chat_id in chats:
            await utils.answer(message, "ℹ️ Этот чат уже в списке разрешённых.")
            return

        chats.add(chat_id)
        self.config["AllowedChats"] = " ".join(str(c) for c in sorted(chats))

        await utils.answer(message, "✅ Автоконвертация включена в этом чате.")

    @command(access="chat_admin", doc="/curdisallow — выключить автоконвертацию в этом чате")
    async def curdisallowcmd(self, message):
        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        chats = self.allowed_chats

        if chat_id not in chats:
            await utils.answer(message, "ℹ️ Этого чата и так нет в списке.")
            return

        chats.discard(chat_id)
        self.config["AllowedChats"] = " ".join(str(c) for c in sorted(chats))

        await utils.answer(message, "✅ Автоконвертация выключена в этом чате.")

    @command(access="owner", doc="/curchats — список чатов с автоконвертацией")
    async def curchatscmd(self, message):
        chats = sorted(self.allowed_chats)

        if not chats:
            await utils.answer(message, "📭 Список разрешённых чатов пуст.")
            return

        listing = "\n".join(f"• <code>{c}</code>" for c in chats)
        await utils.answer(message, f"📋 Чаты с автоконвертацией:\n{listing}")

    # =============================================================
    # .CURTARGETS
    # =============================================================

    @command(
        doc="/curtargets — валюты, в которые конвертируется результат"
    )
    async def curtargetscmd(self, message):
        lines = []

        for code in self.target_currencies:
            flag, symbol = CURRENCY_DISPLAY.get(code, ("💱", code))
            lines.append(f"{flag} {code} ({symbol})")

        await utils.answer(
            message,
            "📋 Результат конвертируется в:\n" + "\n".join(lines) +
            "\n\nИзменить список — настройка TargetCurrencies (/cfg), "
            "коды через пробел, например:\nRUB USD EUR GBP TRY AED",
        )

    # =============================================================
    # .CURALERT / .CURALERTS / .CURALERTDEL
    # =============================================================

    @command(
        doc=(
            "/curalert <валюта1> <валюта2> >|< <число> — уведомить в этом "
            "чате, когда курс пробьёт значение (проверяется раз в "
            "AlertCheckInterval секунд)\nПример: /curalert USD RUB > 100"
        )
    )
    async def curalertcmd(self, message):
        args = utils.get_args_raw(message)

        if not args:
            await utils.answer(
                message,
                "❌ Пример:\n<code>/curalert USD RUB > 100</code>\n"
                "Сообщу, когда 1 USD станет дороже 100 RUB.",
            )
            return

        parsed = self._parse_alert_args(args)

        if not parsed:
            await utils.answer(
                message,
                "❌ Не понял условие. Пример:\n<code>/curalert USD RUB > 100</code>",
            )
            return

        source, target, op, value = parsed

        rates = await self.get_rates()

        if not rates:
            await utils.answer(message, "❌ API валют недоступен.")
            return

        missing = [c for c in (source, target) if c not in rates]

        if missing:
            await utils.answer(
                message, f"❌ Валюта {', '.join(missing)} недоступна в API."
            )
            return

        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        alerts = self._load_alerts()
        new_id = max((a.get("id", 0) for a in alerts), default=0) + 1

        alerts.append({
            "id": new_id,
            "chat_id": chat_id,
            "source": source,
            "target": target,
            "op": op,
            "value": value,
        })
        self._save_alerts(alerts)

        current = self.convert_value(1, source, target, rates)
        flag_s, sym_s = CURRENCY_DISPLAY.get(source, ("💱", source))
        flag_t, sym_t = CURRENCY_DISPLAY.get(target, ("💱", target))
        direction = "больше" if op == ">" else "меньше"

        await utils.answer(
            message,
            f"🔔 Оповещение #{new_id} создано.\n"
            f"Сообщу, когда 1 {flag_s} {source} станет {direction} "
            f"{self.format_number(value)} {target}.\n"
            f"Сейчас: 1 {flag_s} {source} = "
            f"{self.format_number(current)} {flag_t} {target}",
        )

    @command(doc="/curalerts — список оповещений по курсу в этом чате")
    async def curalertscmd(self, message):
        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        alerts = [a for a in self._load_alerts() if a.get("chat_id") == chat_id]

        if not alerts:
            await utils.answer(message, "📭 В этом чате нет активных оповещений.")
            return

        lines = []

        for alert in alerts:
            source, target = alert.get("source"), alert.get("target")
            op, value = alert.get("op"), alert.get("value")
            sign = "выше" if op == ">" else "ниже"
            lines.append(
                f"#{alert.get('id')}: 1 {source} {sign} "
                f"{self.format_number(value)} {target}"
            )

        await utils.answer(
            message,
            "🔔 Активные оповещения:\n" + "\n".join(lines) +
            "\n\nУдалить: /curalertdel <номер>",
        )

    @command(doc="/curalertdel <номер> — удалить оповещение по курсу")
    async def curalertdelcmd(self, message):
        args = utils.get_args_raw(message)

        try:
            alert_id = int(args.strip())
        except (ValueError, AttributeError):
            await utils.answer(message, "❌ Пример: /curalertdel 1")
            return

        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            await utils.answer(message, "❌ Не удалось получить ID чата.")
            return

        alerts = self._load_alerts()
        remaining = [
            a for a in alerts
            if not (a.get("id") == alert_id and a.get("chat_id") == chat_id)
        ]

        if len(remaining) == len(alerts):
            await utils.answer(message, f"❌ Оповещение #{alert_id} не найдено.")
            return

        self._save_alerts(remaining)
        await utils.answer(message, f"✅ Оповещение #{alert_id} удалено.")

    # =============================================================
    # WATCHER
    # =============================================================

    def _command_prefix(self) -> str:
        return "/"

    def _already_processed(self, chat_id: int, message_id: int) -> bool:
        """Не даёт ответить дважды на одно и то же сообщение — например,
        если его отредактировали после первого автоответа."""

        key = (chat_id, message_id)

        if key in self._processed_messages:
            return True

        self._processed_messages[key] = None

        if len(self._processed_messages) > MAX_PROCESSED_CACHE:
            self._processed_messages.popitem(last=False)

        return False

    # =============================================================
    # РАСПОЗНАВАНИЕ ВАЛЮТ НА КАРТИНКАХ
    # =============================================================

    def _build_ocr_matchers(self) -> None:
        """Склейка строк OCR: цена и валюта часто оказываются на соседних
        строках ("1 299" / "₽"). Валюта должна стоять на строке одна."""

        symbols = "|".join(re.escape(s) for s in SYMBOL_CURRENCIES)
        core = self._alias_pattern.pattern

        self._ocr_join_after = re.compile(
            rf"(\d)[ \t]*\n+[ \t]*(?=(?:{symbols}|{core})[ \t]*(?:\n|$))"
        )
        self._ocr_join_before = re.compile(
            rf"((?:{symbols})|{core})[ \t]*\n+[ \t]*(?=\d)"
        )

    @staticmethod
    def _is_image_message(msg) -> bool:
        """Фото или файл-картинка (без стикеров, гифок и превью ссылок)."""

        if msg is None:
            return False

        if getattr(msg, "photo", None):
            return True

        doc = getattr(msg, "document", None)
        mime = (getattr(doc, "mime_type", "") or "") if doc is not None else ""

        return mime.startswith("image/") and mime != "image/gif"

    @staticmethod
    def _sniff_mime(data: bytes) -> str:
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        if data[:2] == b"BM":
            return "image/bmp"
        return "application/octet-stream"

    @classmethod
    def _prepare_image(
        cls, data: bytes, limit: int, max_side: int = 2000
    ) -> Tuple[bytes, str]:
        """Приводит картинку к размеру/формату, который примет сервис:
        уменьшает, перекодирует в JPEG. Без Pillow отдаёт как есть."""

        mime = cls._sniff_mime(data)

        try:
            from PIL import Image, ImageOps
        except Exception:
            return data, mime

        try:
            img = Image.open(io.BytesIO(data))
            img.load()

            if (
                len(data) <= limit
                and max(img.size) <= max_side
                and mime in ("image/jpeg", "image/png")
            ):
                return data, mime

            img = ImageOps.exif_transpose(img)

            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            scale = min(1.0, max_side / max(img.size))

            if scale < 1.0:
                img = img.resize(
                    (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                    Image.LANCZOS,
                )

            quality = 88

            while True:
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality, optimize=True)
                out = buf.getvalue()

                if len(out) <= limit or (quality <= 50 and min(img.size) <= 400):
                    return out, "image/jpeg"

                if quality > 55:
                    quality -= 11
                else:
                    img = img.resize(
                        (max(1, int(img.width * 0.8)), max(1, int(img.height * 0.8))),
                        Image.LANCZOS,
                    )
        except Exception:
            logger.exception("Не удалось подготовить картинку, отправляю как есть")
            return data, mime

    async def _download_image(self, msg) -> Optional[bytes]:
        try:
            if getattr(msg, "photo", None):
                file = msg.photo[-1]          # самая большая версия фото
            else:
                file = msg.document

            if file.file_size and file.file_size > IMAGE_MAX_BYTES:
                return None

            buf = io.BytesIO()
            await self.bot.download(file, destination=buf)
            data = buf.getvalue()
        except Exception:
            logger.exception("Не удалось скачать картинку")
            return None

        if not data or len(data) > IMAGE_MAX_BYTES:
            return None

        return bytes(data)

    # ---------------------------------------------------------- движки

    def _tesseract_available(self) -> bool:
        if self._tess_ok is None:
            try:
                import pytesseract  # noqa: F401
                from PIL import Image  # noqa: F401

                self._tess_ok = shutil.which("tesseract") is not None
            except Exception:
                self._tess_ok = False

        return bool(self._tess_ok)

    @staticmethod
    def _tesseract_sync(data: bytes) -> str:
        import pytesseract
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img).convert("L")

        # мелкие картинки (ценники, скриншоты) читаются заметно лучше с апскейлом
        longest = max(img.size)
        if longest < 1200:
            factor = min(3.0, 1200 / longest)
            img = img.resize(
                (int(img.width * factor), int(img.height * factor)), Image.LANCZOS
            )

        img = ImageOps.autocontrast(img)

        try:
            available = pytesseract.get_languages(config="")
        except Exception:
            available = []

        lang = "+".join(code for code in ("rus", "eng") if code in available) or "eng"

        # psm 6 — плотный текст (чеки), psm 11 — разрозненные надписи (ценники)
        parts = [
            pytesseract.image_to_string(img, lang=lang, config=f"--psm {psm}", timeout=25)
            for psm in (6, 11)
        ]

        return "\n\n".join(p for p in parts if p.strip())

    async def _ocr_tesseract(self, data: bytes) -> str:
        loop = asyncio.get_running_loop()

        return await asyncio.wait_for(
            loop.run_in_executor(None, self._tesseract_sync, data),
            OCR_TIMEOUT + 30,
        )

    async def _ocr_ocrspace(self, data: bytes) -> str:
        key = (self.config["OCRSpaceKey"] or "").strip() or OCRSPACE_DEMO_KEY
        img, mime = self._prepare_image(data, OCRSPACE_MAX_BYTES, 2000)
        ext = {"image/png": "png", "image/jpeg": "jpg"}.get(mime)

        if ext is None:
            raise RuntimeError("формат картинки не поддерживается (нужен Pillow)")

        session = await self._get_session()
        last_error = "нет ответа"
        answered = False

        # движок 2 лучше читает цифры и символы, 1 — запасной с русским языком
        for engine, language in ((2, "auto"), (1, "rus")):
            form = aiohttp.FormData()
            form.add_field("apikey", key)
            form.add_field("language", language)
            form.add_field("OCREngine", str(engine))
            form.add_field("scale", "true")
            form.add_field("detectOrientation", "true")
            form.add_field("isOverlayRequired", "false")
            form.add_field("file", img, filename=f"image.{ext}", content_type=mime)

            async with session.post(
                OCRSPACE_URL,
                data=form,
                timeout=aiohttp.ClientTimeout(total=OCR_TIMEOUT),
            ) as response:
                if response.status != 200:
                    last_error = f"HTTP {response.status}"
                    continue

                body = await response.json(content_type=None)

            if not isinstance(body, dict):
                continue

            if body.get("IsErroredOnProcessing"):
                msg = body.get("ErrorMessage")
                last_error = str(msg[0] if isinstance(msg, list) and msg else msg or "ошибка OCR.space")
                continue

            answered = True
            parts = [
                r.get("ParsedText", "")
                for r in (body.get("ParsedResults") or [])
                if isinstance(r, dict)
            ]
            result = "\n".join(p for p in parts if p).strip()

            if result:
                return result

        if answered:
            return ""

        raise RuntimeError(last_error)

    async def _ocr_vision(self, data: bytes) -> List[Tuple[float, str]]:
        key = (self.config["VisionKey"] or "").strip()

        if not key:
            raise RuntimeError("не задан VisionKey")

        url = (self.config["VisionURL"] or "").strip() or DEFAULT_VISION_URL
        model = (self.config["VisionModel"] or "").strip() or DEFAULT_VISION_MODEL

        img, mime = self._prepare_image(data, VISION_MAX_BYTES, 1600)

        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            raise RuntimeError("формат картинки не поддерживается")

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": VISION_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime};base64,"
                                + base64.b64encode(img).decode("ascii")
                            },
                        },
                        {"type": "text", "text": "Find all money amounts."},
                    ],
                },
            ],
        }

        session = await self._get_session()

        async with session.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {key}"},
            timeout=aiohttp.ClientTimeout(total=OCR_TIMEOUT),
        ) as response:
            body = await response.json(content_type=None)

            if response.status != 200:
                err = body.get("error") if isinstance(body, dict) else None
                detail = err.get("message") if isinstance(err, dict) else err
                raise RuntimeError(f"HTTP {response.status} {detail or ''}".strip()[:200])

        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError("неожиданный ответ API")

        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )

        return self._parse_vision_json(str(content or ""))

    @classmethod
    def _parse_vision_json(cls, content: str) -> List[Tuple[float, str]]:
        match = re.search(r"\{.*\}|\[.*\]", content, re.S)

        if not match:
            return []

        try:
            data = json.loads(match.group(0))
        except ValueError:
            return []

        entries = data.get("items") if isinstance(data, dict) else data
        items: List[Tuple[float, str]] = []

        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue

            code = str(entry.get("currency") or "").strip().upper()
            code = {"RMB": "CNY"}.get(code, code)

            if code not in CURRENCY_ALIASES:
                continue

            amount = entry.get("amount")

            if isinstance(amount, str):
                amount = cls._parse_amount(amount.replace("\u00a0", " "))

            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                continue

            amount = float(amount)

            if math.isfinite(amount) and 0 < amount <= MAX_AMOUNT:
                items.append((amount, code))

        return items

    # ---------------------------------------------------------- разбор текста OCR

    def _prepare_ocr_text(self, text: str, ruble_fix: bool = False) -> str:
        text = text.translate(SPACE_TRANS).replace("\r", "\n")

        # типичные ошибки OCR внутри чисел: "1O0" → "100", "1l5" → "115"
        text = re.sub(r"(?<=\d)[OoОо](?=\d)", "0", text)
        text = re.sub(r"(?<=\d)[lI|](?=\d)", "1", text)

        text = self._ocr_join_after.sub(r"\1 ", text)
        text = self._ocr_join_before.sub(r"\1 ", text)

        if ruble_fix:
            text = RUBLE_OCR_RE.sub(r"\1 ₽", text)

        return text

    def _items_from_text(self, text: str) -> List[Tuple[float, str]]:
        found: list = []

        for ruble_fix in (False, True):
            found = self._scan(self._prepare_ocr_text(text, ruble_fix))

            if found:
                break

        items: List[Tuple[float, str]] = []
        seen = set()

        for entry in found:
            key = (round(entry[0], 6), entry[1])

            if key not in seen:
                seen.add(key)
                items.append((entry[0], entry[1]))

        return items

    # ---------------------------------------------------------- конвейер

    def _backend_order(self) -> List[str]:
        mode = self.config["OCRBackend"]

        if mode in BACKEND_NAMES:
            return [mode]

        order = []

        if (self.config["VisionKey"] or "").strip():
            order.append("vision")

        if self._tesseract_available():
            order.append("tesseract")

        order.append("ocrspace")
        return order

    async def _recognize(self, data: bytes, exhaustive: bool) -> dict:
        """Возвращает {'items': [(сумма, валюта)], 'text': str, 'backend': str|None,
        'errors': [str]}. exhaustive=True (команда) — если первый движок ничего не
        нашёл, пробуем следующие; автоматический режим останавливается на первом."""

        cache_key = (hashlib.sha1(data).hexdigest(), self.config["OCRBackend"], exhaustive)
        cached = self._image_cache.get(cache_key)

        if cached is not None:
            self._image_cache.move_to_end(cache_key)
            return cached

        result: dict = {"items": [], "text": "", "backend": None, "errors": []}

        for backend in self._backend_order():
            try:
                if backend == "vision":
                    text = ""
                    items = await self._ocr_vision(data)
                else:
                    if backend == "tesseract":
                        text = await self._ocr_tesseract(data)
                    else:
                        text = await self._ocr_ocrspace(data)

                    items = self._items_from_text(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Распознавание (%s) не удалось: %s", backend, exc)
                result["errors"].append(f"{BACKEND_NAMES[backend]}: {exc}")
                continue

            result["backend"] = backend

            if text:
                result["text"] = text

            if items:
                result["items"] = items
                break

            if not exhaustive:
                break

        if result["backend"] is not None:
            self._image_cache[cache_key] = result

            if len(self._image_cache) > IMAGE_CACHE_SIZE:
                self._image_cache.popitem(last=False)

        return result

    def _render_image_items(
        self,
        items: List[Tuple[float, str]],
        rates: Dict[str, float],
        target: Optional[str],
        limit: int,
    ) -> str:
        blocks = []

        for amount, currency in items:
            if currency not in rates:
                continue

            block = self.make_result(
                amount, currency, rates, [target] if target else None
            )

            if block:
                blocks.append(block)

        extra = len(blocks) - limit
        blocks = blocks[:limit]

        if not blocks:
            return ""

        output = "\n\n".join(blocks)

        if extra > 0:
            output += f"\n\n➕ Ещё сумм на картинке: {extra}"

        return output

    async def _auto_image(self, message, chat_id: int) -> None:
        cooldown = int(self.config["ImageCooldown"])
        now = time.time()

        if now - self._image_last.get(chat_id, 0.0) < cooldown:
            return

        self._image_last[chat_id] = now

        data = await self._download_image(message)

        if not data:
            return

        async with self._image_sem:
            result = await self._recognize(data, exhaustive=False)

        if not result["items"]:
            return

        rates = await self.get_rates()

        if not rates:
            return

        body = self._render_image_items(
            result["items"], rates, None, int(self.config["MaxAutoResults"])
        )

        if body:
            await self._reply(message, "🖼 <b>На картинке:</b>\n\n" + body)

    async def _auto_image_safe(self, message, chat_id: int) -> None:
        try:
            await self._auto_image(message, chat_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка автораспознавания картинки")

    @command(
        doc=(
            "/curimg [валюта] [текст] — найти суммы на картинке и конвертировать\n"
            "Ответьте командой на фото/скриншот/ценник/чек или отправьте картинку "
            "с подписью /curimg\n"
            "Валюта в конце — конвертировать только в неё: /curimg RUB\n"
            "Слово «текст» — показать, что именно распознано"
        )
    )
    async def curimgcmd(self, message):
        args = (utils.get_args_raw(message) or "").strip()

        source = None

        if self._is_image_message(message):
            source = message
        else:
            reply = message.reply_to_message

            if self._is_image_message(reply):
                source = reply

        if source is None:
            await utils.answer(
                message,
                "❌ Ответьте командой на картинку (фото, скриншот, ценник, чек) "
                "или отправьте картинку с подписью <code>/curimg</code>.",
            )
            return

        show_text = bool(re.search(r"(?i)(?<!\w)(?:текст|text|raw)(?!\w)", args))
        target = None

        for token in re.split(r"\s+", args):
            code = self._alias_map.get(token.strip(".,!?;:()").lower())

            if code:
                target = code

        status = await utils.answer(message, "🔎 Распознаю картинку…")

        if isinstance(status, (list, tuple)):
            status = status[0] if status else message
        elif status is None:
            status = message

        data = await self._download_image(source)

        if not data:
            await utils.answer(
                status, "❌ Не удалось скачать картинку (или она больше 12 МБ)."
            )
            return

        async with self._image_sem:
            result = await self._recognize(data, exhaustive=True)

        rates = await self.get_rates()

        if not rates:
            await utils.answer(status, "❌ API валют недоступен.")
            return

        if target and target not in rates:
            await utils.answer(status, f"❌ Валюта {target} сейчас недоступна в API.")
            return

        body = (
            self._render_image_items(
                result["items"], rates, target, IMAGE_COMMAND_LIMIT
            )
            if result["items"]
            else ""
        )

        if not body:
            lines = ["🤷 Не нашёл на картинке сумм с валютой."]

            if result["backend"] is None and result["errors"]:
                lines = ["❌ Не удалось распознать картинку."]

            if result["errors"]:
                lines.append("")
                lines.extend(f"• {escape(e)}" for e in result["errors"])

            if show_text and result["text"]:
                lines.append("")
                lines.append("<b>Распознанный текст:</b>")
                lines.append(f"<code>{escape(result['text'][:1500])}</code>")

            await utils.answer(status, "\n".join(lines))
            return

        name = BACKEND_NAMES.get(result["backend"], "")
        output = f"🖼 <b>На картинке</b> <i>({name})</i>:\n\n{body}"

        if show_text and result["text"]:
            output += f"\n\n<b>Распознанный текст:</b>\n<code>{escape(result['text'][:1200])}</code>"

        await utils.answer(status, output + self._footer_suffix())

    # =============================================================
    # АВТООТВЕТЫ В ЧАТАХ
    # =============================================================

    async def _reply(self, message, text: str) -> None:
        try:
            await message.reply(text, parse_mode="HTML")
        except Exception:
            logger.exception("Не удалось отправить ответ в чат")

    async def _process_text(self, message, text: str) -> bool:
        """Обрабатывает текст сообщения. True — в нём были сумма, выражение
        или запрос курса (картинку тогда уже не трогаем)."""

        if self.config["AutoCalculator"]:
            expr = self._detect_expression(text, strict=True)

            if expr:
                output = self._render_expression(expr, report_errors=False)

                if output:
                    await self._reply(message, output)
                    return True

        conversions = self.find_conversions_with_targets(text)

        if not conversions:
            # сумм не нашли — может, это запрос курса без суммы
            # ("USD RUB", "какой курс доллара к рублю")
            pair = self._detect_bare_pair_in_text(text)

            if not pair:
                return False

            rates = await self.get_rates()

            if rates:
                block = self._format_bare_pair(*pair, rates)

                if block:
                    await self._reply(message, block)

            return True

        limit = int(self.config["MaxAutoResults"])
        truncated = len(conversions) > limit
        conversions = conversions[:limit]

        rates = await self.get_rates()

        if not rates:
            return True

        blocks = []

        for amount, currency, target in conversions:
            if currency not in rates:
                continue

            explicit = target if target and target in rates and target != currency else None
            block = self.make_result(amount, currency, rates, [explicit] if explicit else None)

            if block:
                blocks.append(block)

        if not blocks:
            return True

        output = "\n\n".join(blocks)

        if truncated:
            output += (
                "\n\n➕ В сообщении есть ещё валюты — используйте /cur "
                "для полного списка."
            )

        await self._reply(message, output)
        return True

    @watcher()
    async def watch(self, message):
        if not self.config["Enabled"]:
            return

        user = getattr(message, "from_user", None)
        if user is not None and user.is_bot:
            return

        text = utils.text_of(message) or ""
        has_image = bool(self.config["AutoImage"]) and self._is_image_message(message)

        if not text and not has_image:
            return

        # не реагируем на команды (свои и чужие) — иначе "/cur 100 USD RUB"
        # триггерит и саму команду, и автоответ поверх неё
        if text and utils.is_command_text(text):
            return

        if not self.is_allowed_chat(message):
            return

        message_id = getattr(message, "id", None)
        try:
            chat_id = int(utils.get_chat_id(message))
        except Exception:
            chat_id = getattr(message, "chat_id", None)

        if chat_id is not None and message_id is not None:
            if self._already_processed(int(chat_id), int(message_id)):
                return

        if text and await self._process_text(message, text):
            return

        if has_image and chat_id is not None:
            # распознавание долгое — не держим обработчик, работаем в фоне
            task = asyncio.ensure_future(self._auto_image_safe(message, int(chat_id)))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    # =============================================================
    # .CURTEST / .CURHELP
    # =============================================================

    @command(access="owner", doc="/curtest — проверить API курсов и распознавание картинок")
    async def curtestcmd(self, message):
        rates = await self.get_rates()

        if not rates:
            await utils.answer(message, "❌ API валют недоступен.")
            return

        lines = []

        for code in self.target_currencies:
            flag, _symbol = self._display(code)
            value = rates.get(code)
            shown = self.format_number(value, code) if value else "—"
            lines.append(f"{flag} <b>{code}</b>: {shown} за 1 €")

        vision_key = (self.config["VisionKey"] or "").strip()
        ocr_key = (self.config["OCRSpaceKey"] or "").strip()
        tess = self._tesseract_available()

        if ocr_key == OCRSPACE_DEMO_KEY:
            ocr_state = "демо-ключ (лимиты жёсткие)"
        else:
            ocr_state = "свой ключ" if ocr_key else "нет ключа"

        engines = [
            f"{'✅' if vision_key else '➖'} ИИ-vision: "
            + (escape(str(self.config["VisionModel"])) if vision_key else "нет VisionKey"),
            f"{'✅' if tess else '➖'} Tesseract: "
            + ("установлен" if tess else "не найден"),
            f"{'✅' if ocr_key else '➖'} OCR.space: {ocr_state}",
        ]

        auto = "включено" if self.config["AutoImage"] else "выключено"

        await utils.answer(
            message,
            "✅ <b>API работает!</b>\n\n"
            f"💱 Доступно валют: {len(rates)}\n\n"
            + "\n".join(lines)
            + "\n\n🖼 <b>Распознавание картинок</b> "
            f"(режим: {escape(str(self.config['OCRBackend']))})\n"
            + "\n".join(engines)
            + f"\nАвтораспознавание в чатах: {auto}"
            + self._footer_suffix(),
        )

    @command(doc="/curhelp — все возможности модуля")
    async def curhelpcmd(self, message):
        p = self._command_prefix()

        await utils.answer(
            message,
            "💱 <b>CurrencyConverter</b>\n\n"
            "<b>Автоматически в разрешённых чатах:</b> суммы в тексте "
            "(<code>100 USD</code>, <code>5к евро</code>, <code>$20</code>), "
            "запрос курса (<code>USD RUB</code>), калькулятор "
            "(<code>15% от 200</code>)\n\n"
            "<b>Команды</b>\n"
            f"<code>{p}cur 100 USD</code> — конвертировать "
            f"(<code>{p}cur 5к евро RUB</code>, <code>{p}cur USD RUB</code>)\n"
            f"<code>{p}curimg</code> — суммы на картинке (ответом на фото)\n"
            f"<code>{p}calc 2+2*3</code> — калькулятор\n"
            f"<code>{p}curalert USD RUB &gt; 100</code> — оповещение по курсу "
            f"(<code>{p}curalerts</code>, <code>{p}curalertdel</code>)\n"
            f"<code>{p}curallow</code> / <code>{p}curdisallow</code> / "
            f"<code>{p}curchats</code> — чаты с автоконвертацией\n"
            f"<code>{p}curtargets</code>, <code>{p}curtest</code>, "
            f"<code>{p}curcache</code>, <code>{p}curid</code>\n\n"
            "Настройки — <code>/cfg CurrencyConverter</code>",
        )

    # =============================================================
    # .CURCACHE
    # =============================================================

    @command(access="owner", doc="/curcache — очистить кеш курсов")
    async def curcachecmd(self, message):
        self._rates = None
        self._rates_time = 0

        await utils.answer(message, "✅ Кеш курсов очищен.")
