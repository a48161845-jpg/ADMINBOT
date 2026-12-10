"""Валидаторы значений настроек (аналог hikka loader.validators)."""

import re
from typing import Any, List, Optional


class ValidationError(ValueError):
    """Значение настройки не подходит."""


class Validator:
    hidden = False
    kind = "значение"

    def validate(self, value: Any) -> Any:
        return value

    def parse(self, text: str) -> Any:
        """Разбор значения, пришедшего текстом (команда /cfg, переменные окружения)."""
        return self.validate(text)


class String(Validator):
    kind = "строка"

    def validate(self, value):
        if value is None:
            return ""
        return str(value)


class Boolean(Validator):
    kind = "да/нет"

    _TRUE = {"1", "true", "yes", "y", "on", "да", "вкл", "включить"}
    _FALSE = {"0", "false", "no", "n", "off", "нет", "выкл", "выключить"}

    def validate(self, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in self._TRUE:
            return True
        if text in self._FALSE:
            return False
        raise ValidationError("ожидается да/нет (true/false)")


class _Number(Validator):
    cast = float

    def __init__(self, minimum: Optional[float] = None, maximum: Optional[float] = None):
        self.minimum = minimum
        self.maximum = maximum

    def validate(self, value):
        if isinstance(value, bool):
            raise ValidationError("ожидается число")
        try:
            if isinstance(value, str):
                value = value.strip().replace(",", ".")
            number = self.cast(value)
        except (TypeError, ValueError):
            raise ValidationError("ожидается число")
        if self.minimum is not None and number < self.minimum:
            raise ValidationError(f"не меньше {self.minimum}")
        if self.maximum is not None and number > self.maximum:
            raise ValidationError(f"не больше {self.maximum}")
        return number


class Integer(_Number):
    kind = "целое число"
    cast = int


class Float(_Number):
    kind = "число"
    cast = float


class Choice(Validator):
    def __init__(self, options: List[Any]):
        self.options = list(options)
        self.kind = "один из: " + ", ".join(map(str, self.options))

    def validate(self, value):
        for option in self.options:
            if str(option).lower() == str(value).strip().lower():
                return option
        raise ValidationError(self.kind)


class Series(Validator):
    """Список строк. В /cfg вводится по одному элементу в строке."""

    kind = "список (по строке на элемент)"

    def validate(self, value):
        if isinstance(value, str):
            value = value.splitlines()
        if not isinstance(value, (list, tuple)):
            raise ValidationError("ожидается список")
        return [str(item).strip() for item in value if str(item).strip()]


class IdSeries(Series):
    """Список ID чатов/пользователей или @username. Разделители: перевод строки, пробел, запятая."""

    kind = "список ID / @username (по одному в строке)"

    def __init__(self, numeric_only: bool = False):
        self.numeric_only = numeric_only
        if numeric_only:
            self.kind = "список числовых ID (по одному в строке)"

    def validate(self, value):
        if isinstance(value, str):
            value = re.split(r"[\s,;]+", value.strip())
        if not isinstance(value, (list, tuple)):
            raise ValidationError("ожидается список")

        result: List[str] = []
        for raw in value:
            item = str(raw).strip()
            if not item:
                continue
            link = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{4,})/?$", item)
            if link:
                item = "@" + link.group(1)
            if re.fullmatch(r"-?\d+", item):
                norm = str(int(item))
            elif not self.numeric_only and re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", item):
                norm = "@" + item.lstrip("@")
            else:
                raise ValidationError(f"«{item}» не похоже на {'числовой ID' if self.numeric_only else 'ID или @username'}")
            if norm not in result:
                result.append(norm)
        return result


class Hidden(Validator):
    """Обёртка: значение не показывается в /cfg (ключи, токены)."""

    hidden = True

    def __init__(self, inner: Optional[Validator] = None):
        self.inner = inner or String()
        self.kind = self.inner.kind

    def validate(self, value):
        return self.inner.validate(value)

    def parse(self, text):
        return self.inner.parse(text)
