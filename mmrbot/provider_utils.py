"""Общие детали синхронных HTTP-клиентов. В сеть здесь не ходим."""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import Future
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Callable, TypeVar

T = TypeVar("T")
INLINE_WAIT = 10.0  # длинную паузу 429 не ждём в команде — отдаём локальные данные
MAX_BLOCK = 900.0
DEFAULT_BLOCK = 30.0


def retry_after(response) -> float | None:
    """Retry-After в секундах или HTTP-дата. Не спим по NaN/inf или испорченному заголовку."""
    raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (ValueError, TypeError, OverflowError):
        try:
            date = parsedate_to_datetime(str(raw))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = date.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class SingleFlight:
    """Один сетевой вызов на ключ. Ожидающие получают тот же ответ/ошибку, но не блокируют другие ключи."""

    def __init__(self):
        self._pending: dict[int, Future] = {}
        self._lock = threading.Lock()

    def run(self, key: int, load: Callable[[int], T]) -> T:
        with self._lock:
            future = self._pending.get(key)
            owner = future is None
            if owner:
                future = self._pending[key] = Future()
        if not owner:
            return future.result()
        try:
            result = load(key)
            future.set_result(result)
            return result
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[key]
