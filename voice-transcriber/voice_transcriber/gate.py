"""Очередь к движку: голосовые из чата идут раньше фоновой расшифровки длинных записей.

Движок считает по одной записи. При общей очереди «кто раньше» агент, который режет часовую
запись на куски, занимал её надолго, и голосовое клиента получало 503. Теперь обычный запрос
ждёт только текущий кусок, а фоновый (`priority=low`) берёт движок, когда обычных нет.
"""

from __future__ import annotations

import asyncio
from collections import deque


class PriorityGate:
    """Один слот с двумя очередями. Используется из одного event loop, поэтому без блокировок."""

    def __init__(self) -> None:
        self._busy = False
        self._normal: deque[asyncio.Future[None]] = deque()
        self._low: deque[asyncio.Future[None]] = deque()

    async def acquire(self, *, low: bool, timeout: float) -> None:
        """Занимает слот.

        Args:
            low: Фоновый запрос: пропускает вперёд все обычные.
            timeout: Сколько секунд ждать.

        Raises:
            asyncio.TimeoutError: Слот не освободился за timeout.
        """
        if not self._busy:
            self._busy = True
            return
        queue = self._low if low else self._normal
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue.append(turn)
        try:
            await asyncio.wait_for(turn, timeout)
        except BaseException:
            # Слот могли отдать в тот же миг, когда ожидание прервалось: вернуть, иначе он
            # остался бы занят навсегда.
            if turn.done() and not turn.cancelled():
                self.release()
            raise
        finally:
            if turn in queue:
                queue.remove(turn)

    def release(self) -> None:
        """Отдаёт слот следующему ожидающему или освобождает его."""
        for queue in (self._normal, self._low):
            while queue:
                turn = queue.popleft()
                if not turn.done():
                    turn.set_result(None)
                    return
        self._busy = False
