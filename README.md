# Telegram-бот с модулями

Один бот-ядро (`core/` + `main.py`) и подключаемые модули в папке `modules/`.
Модули кладутся **в репозиторий**, а не загружаются через Telegram: добавил файл → перезапустил бота → всё работает.

Сюда перенесены два бывших Hikka-модуля с тем же функционалом:

| Модуль | Что делает |
|---|---|
| `currency_converter.py` | Конвертация валют в тексте и на картинках, калькулятор, оповещения по курсу |
| `report_calc.py` | Подсчёт процентов по отчётам (личка + разрешённая группа) |

## Запуск

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # впиши BOT_TOKEN и свой ADMIN_IDS
python main.py
```

### Настройка бота в @BotFather (важно)

1. **`/setprivacy` → Disable.** Иначе в группах бот видит только команды и не увидит обычные сообщения
   (автоконвертация и приём отчётов не заработают).
2. Для **ReportCalc** сделай бота **администратором** разрешённой группы: Bot API отдаёт информацию об участниках
   только админам.
3. Узнать свой Telegram ID для `ADMIN_IDS` — `@userinfobot`.

## Структура

```
main.py              запуск
core/                ядро: загрузчик модулей, настройки, хранилище, /cfg, /help
modules/
  currency_converter.py
  report_calc.py
  _example.py        шаблон (файлы с «_» не загружаются)
data/storage.json    создаётся сам: настройки модулей и кеши (оповещения, курсы)
```

## Как добавить модуль

```bash
cp modules/_example.py modules/hello.py   # поправь класс, перезапусти бота
```

Модуль — класс-наследник `Module` в любом файле из `modules/`:

```python
from core import ConfigValue, Module, ModuleConfig, command, utils, validators, watcher

class HelloMod(Module):
    name = "Hello"

    def __init__(self):
        self.config = ModuleConfig(ConfigValue("greeting", "Привет", "Приветствие",
                                               validator=validators.String()))

    @command(doc="/hello — поздороваться")          # команда /hello и .hello
    async def hellocmd(self, message):
        await utils.answer(message, self.config["greeting"])

    @watcher()                                       # каждое сообщение, не ставшее командой
    async def on_message(self, message): ...
```

Что есть внутри модуля: `self.bot` (aiogram `Bot`), `self.db` (`get/set/delete` — личное JSON-хранилище),
`self.config`, `self.admin_ids`, хуки `on_load()` / `on_unload()`.
`message` — обычный `aiogram.types.Message`.

Права команды: `@command(access="all" | "chat_admin" | "owner")` (все / админы чата / только `ADMIN_IDS`).
Сломанный модуль не роняет бота: ошибка пишется в лог, остальные работают. Отключить модуль — `DISABLED_MODULES=Имя` в `.env`.
Зависимости модуля добавляй в `requirements.txt`.

## Настройки (замена `.cfg`)

Команды владельца (`ADMIN_IDS`):

```
/cfg                                  список модулей
/cfg CurrencyConverter                все настройки модуля
/cfg CurrencyConverter MaxAutoResults 3
/cfg reset CurrencyConverter MaxAutoResults
/cfg ReportCalc issue_tiers           для списков — каждый пункт с новой строки:
10=1
inf=3
```

Секреты (`VisionKey`, `OCRSpaceKey`) после установки через `/cfg` бот удаляет из чата; их можно
вместо этого задать в `.env`: `CURRENCYCONVERTER_VISIONKEY=...`. Приоритет: `/cfg` → `.env` → значение по умолчанию.
`/modules` — что загружено и что упало, `/help` — команды всех модулей.

## Что изменилось по сравнению с юзерботом

Логика расчётов, парсинга, форматирования и OCR перенесена без изменений (проверено сравнением с оригиналами на
сотнях входов). Изменилась только «обвязка», потому что бот ≠ аккаунт:

- **Команды `/cur`, `/calc`, `/curimg`, `/pcalc`…** вместо `.cur`. Вариант с точкой тоже работает, но только если у бота
  выключен privacy mode. `.%` в ReportCalc остаётся текстовым триггером (Telegram не разрешает команду `/%`), рядом есть `/percent`.
- **Ответы приходят от имени бота**, а не редактированием твоего сообщения.
- **CurrencyConverter**: в личке с ботом автоконвертация включена всегда (`AllowPrivate`); список `AllowedChats` по умолчанию
  пуст (раньше там были два личных ID автора). `/curallow` и `/curdisallow` — для админов чата, `/curchats`, `/curtest`,
  `/curcache` — для владельца.
- **ReportCalc**: «участник группы» проверяется через `getChatMember` (нужен бот-админ в группе). Защита от зацикливания
  больше не нужна — бот не видит собственные сообщения.
- **Бонус премиум-эмодзи** в ReportCalc: Bot API отдаёт эмодзи-статус только пользователям, которые уже писали боту
  (нажали `/start`). Остальным бонус не начисляется — это ограничение Telegram, обойти нельзя.
- Бот не обрабатывает **редактирование** сообщений и не скачивает файлы больше 20 МБ (лимит Bot API).
- Пользовательские файлы (картинки для OCR) скачиваются ботом; при `AutoImage` они уходят во внешний сервис распознавания — как и раньше.
