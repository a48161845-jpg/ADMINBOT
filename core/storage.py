"""Простое JSON-хранилище: у каждого модуля своё пространство имён."""

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)


class Storage:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self._data = {k: v for k, v in data.items() if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("Не удалось прочитать %s — начинаю с пустого хранилища", self.path)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, ensure_ascii=False)
                os.replace(tmp, self.path)  # атомарно: файл не повредится при падении
            except Exception:
                logger.exception("Не удалось сохранить хранилище")
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def namespace(self, name: str) -> "ModuleDB":
        return ModuleDB(self, name)


class ModuleDB:
    """db модуля: get/set/delete. Значения должны быть JSON-сериализуемы."""

    def __init__(self, storage: Storage, namespace: str):
        self._storage = storage
        self._ns = namespace

    def _bucket(self) -> Dict[str, Any]:
        return self._storage._data.setdefault(self._ns, {})

    def get(self, key: str, default: Any = None) -> Any:
        return self._bucket().get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._bucket()[key] = value
        self._storage.save()

    def delete(self, key: str) -> None:
        if self._bucket().pop(key, None) is not None:
            self._storage.save()
