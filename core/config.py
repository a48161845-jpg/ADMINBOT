"""Настройки модулей: значения по умолчанию + изменения через /cfg + env."""

import logging
import os
from collections import OrderedDict
from typing import Any, Callable, Dict, Iterable, Optional

from . import validators as validators_mod
from .validators import ValidationError, Validator

logger = logging.getLogger(__name__)

_CFG_KEY = "__config__"


class ConfigValue:
    def __init__(
        self,
        key: str,
        default: Any,
        doc: str = "",
        validator: Optional[Validator] = None,
        main_only: bool = False,
    ):
        self.key = key
        self.main_only = main_only      # менять может только главный админ
        self.doc = doc
        self.validator = validator or validators_mod.String()
        try:
            self.default = self.validator.validate(default)
        except ValidationError:
            self.default = default


class ModuleConfig:
    """Словарь настроек модуля.

    Приоритет значения: /cfg (хранится в data/) → переменная окружения
    <МОДУЛЬ>_<КЛЮЧ> (например CURRENCYCONVERTER_VISIONKEY) → значение по умолчанию.
    """

    def __init__(self, *values: ConfigValue):
        self._values: "OrderedDict[str, ConfigValue]" = OrderedDict(
            (v.key, v) for v in values
        )
        self._data: Dict[str, Any] = {}
        self._db = None
        self._env_prefix = ""
        self.on_change: Optional[Callable[[str], None]] = None   # вызывается после изменения/сброса

    # --- подключение к хранилищу (делает загрузчик) ---------------------
    def bind(self, db, module_name: str) -> None:
        self._db = db
        self._env_prefix = module_name.upper().replace(" ", "") + "_"
        stored = db.get(_CFG_KEY, {}) or {}

        for key, cv in self._values.items():
            value, found = None, False

            if key in stored:
                try:
                    value, found = cv.validator.validate(stored[key]), True
                except ValidationError:
                    logger.warning("Настройка %s.%s повреждена, беру по умолчанию", module_name, key)

            if not found:
                env = os.environ.get(self._env_prefix + key.upper())
                if env is not None:
                    try:
                        value, found = cv.validator.parse(env), True
                    except ValidationError as exc:
                        logger.warning("Переменная окружения для %s.%s не подошла: %s", module_name, key, exc)

            self._data[key] = value if found else cv.default

    # --- доступ ----------------------------------------------------------
    def __getitem__(self, key: str) -> Any:
        if key not in self._values:
            raise KeyError(key)
        if key in self._data:
            return self._data[key]
        return self._values[key].default  # модуль ещё не подключён к хранилищу

    def __setitem__(self, key: str, value: Any) -> None:
        cv = self._values.get(key)
        if cv is None:
            raise KeyError(key)
        value = cv.validator.validate(value)  # может бросить ValidationError
        self._data[key] = value
        self._persist(key, value)
        self._changed(key)

    def reset(self, key: str) -> None:
        self._data[key] = self._values[key].default
        if self._db is not None:
            stored = dict(self._db.get(_CFG_KEY, {}) or {})
            stored.pop(key, None)
            self._db.set(_CFG_KEY, stored)
        self._changed(key)

    def _changed(self, key: str) -> None:
        if self.on_change is not None:
            try:
                self.on_change(key)
            except Exception:
                logger.exception("on_change(%s) упал", key)

    def set_from_text(self, key: str, text: str) -> Any:
        self[key] = self._values[key].validator.parse(text)
        return self._data[key]

    def _persist(self, key: str, value: Any) -> None:
        if self._db is None:
            return
        stored = dict(self._db.get(_CFG_KEY, {}) or {})
        stored[key] = value
        self._db.set(_CFG_KEY, stored)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: str) -> bool:
        return key in self._values

    def definitions(self) -> Iterable[ConfigValue]:
        return self._values.values()
