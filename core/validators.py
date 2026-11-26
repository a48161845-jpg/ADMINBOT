"""Валидаторы значений настроек (аналог hikka loader.validators)."""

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
