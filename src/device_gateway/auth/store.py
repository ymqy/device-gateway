"""Tiny thread-safe JSON file store for OAuth state (clients, codes, tokens).

Single-process gateway, low write volume: a lock + atomic rewrite is enough.
The file is kept at mode 0600 because it holds tokens.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

_EMPTY: dict[str, Any] = {
    "clients": {},
    "tickets": {},
    "codes": {},
    "access": {},
    "refresh": {},
}


class JsonStore:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return json.loads(json.dumps(_EMPTY))
        if not isinstance(data, dict):
            return json.loads(json.dumps(_EMPTY))
        merged: dict[str, Any] = json.loads(json.dumps(_EMPTY))
        merged.update(data)
        return merged

    def _write(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._path)

    def data(self) -> dict[str, Any]:
        """Snapshot read; callers must treat the returned dict as read-only."""
        with self._lock:
            return self._read()

    def mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """Read-modify-write under the lock; fn mutates the dict in place and returns a value.

        The write happens even if fn raises, so partial mutations (e.g. a consumed
        one-shot ticket on a failed approval) are persisted.
        """
        with self._lock:
            data = self._read()
            try:
                return fn(data)
            finally:
                self._write(data)
