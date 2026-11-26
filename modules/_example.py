"""Шаблон модуля. Файлы, имя которых начинается с «_», бот не загружает.

Как сделать свой модуль:
    1. скопируй этот файл, например:  cp modules/_example.py modules/hello.py
    2. поправь класс — и перезапусти бота. Больше ничего регистрировать не нужно.
"""

from core import ConfigValue, Module, ModuleConfig, command, utils, validators, watcher


class HelloMod(Module):
    """Пример: приветствие, счётчик в хранилище и настройка"""

    name = "Hello"                      # имя в /help и /cfg (по умолчанию — имя класса без «Mod»)

    def __init__(self):
        # Настройки меняются командой /cfg Hello greeting Привет!
        self.config = ModuleConfig(
            ConfigValue(
                "greeting",
                "Привет",
                "Чем здороваться",
                validator=validators.String(),
            ),
        )

    async def on_load(self):
        # Вызывается один раз при старте. Здесь можно запускать фоновые задачи.
        # Доступно: self.bot (aiogram.Bot), self.db, self.config, self.admin_ids
        pass

    # Команда /hello (и .hello). Имя берётся из имени метода без «cmd».
    @command(doc="/hello — поздороваться и посчитать, сколько раз это делали")
    async def hellocmd(self, message):
        count = self.db.get("count", 0) + 1       # личное хранилище модуля (JSON)
        self.db.set("count", count)

        name = utils.escape_html(message.from_user.full_name)
        await utils.answer(message, f"{self.config['greeting']}, <b>{name}</b>! Это раз №{count}.")

    # Команда только для владельцев бота (ADMIN_IDS): access="owner".
    # Для админов чата — access="chat_admin".
    @command("resethello", access="owner", doc="/resethello — обнулить счётчик")
    async def reset_counter(self, message):
        self.db.set("count", 0)
        await utils.answer(message, "✅ Счётчик обнулён.")

    # Вызывается для каждого сообщения, которое не оказалось командой.
    # Не забудь отфильтровать лишнее и не отвечай на каждое сообщение подряд.
    @watcher()
    async def on_message(self, message):
        text = utils.text_of(message)
        if text.lower().strip() == "кто тут?":
            await message.reply("Я тут 👋")
