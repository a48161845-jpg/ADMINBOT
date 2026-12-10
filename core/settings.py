"""Настройки запуска из переменных окружения / файла .env."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Set

from dotenv import load_dotenv


@dataclass
class Settings:
    token: str
    admin_ids: Set[int] = field(default_factory=set)
    admin_list: List[int] = field(default_factory=list)   # в порядке из .env; первый = главный админ
    data_dir: Path = Path("data")
    modules_dir: Path = Path("modules")
    disabled_modules: Set[str] = field(default_factory=set)
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()

        token = os.environ.get("BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit("Не задан BOT_TOKEN (токен от @BotFather) — см. .env.example")

        admins = set()
        ordered: List[int] = []
        for raw in os.environ.get("ADMIN_IDS", "").replace(",", " ").split():
            try:
                value = int(raw)
                admins.add(value)
                if value not in ordered:
                    ordered.append(value)
            except ValueError:
                raise SystemExit(f"ADMIN_IDS: «{raw}» — не числовой Telegram ID")

        disabled = {
            n.strip().lower()
            for n in os.environ.get("DISABLED_MODULES", "").replace(",", " ").split()
            if n.strip()
        }

        return cls(
            token=token,
            admin_ids=admins,
            admin_list=ordered,
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            disabled_modules=disabled,
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )
