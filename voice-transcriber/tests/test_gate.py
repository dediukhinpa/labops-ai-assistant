"""Очередь к движку: порядок, таймаут, отмена."""

from __future__ import annotations

import asyncio

import pytest

from voice_transcriber.gate import PriorityGate

WAIT_SEC = 5.0
SHORT_SEC = 0.01


def test_normal_overtakes_low() -> None:
    """Голосовое из чата, пришедшее позже фоновых кусков, идёт первым."""

    async def scenario() -> list[str]:
        gate, order = PriorityGate(), []

        async def job(name: str, low: bool) -> None:
            await gate.acquire(low=low, timeout=WAIT_SEC)
            order.append(name)
            gate.release()

        await gate.acquire(low=True, timeout=WAIT_SEC)
        tasks = []
        for name, low in (("low1", True), ("low2", True), ("chat1", False), ("chat2", False)):
            tasks.append(asyncio.create_task(job(name, low)))
            await asyncio.sleep(0)
        gate.release()
        await asyncio.gather(*tasks)
        return order

    assert asyncio.run(scenario()) == ["chat1", "chat2", "low1", "low2"]


def test_timeout_leaves_gate_usable() -> None:
    """Не дождавшийся уходит с TimeoutError, слот после него работает."""

    async def scenario() -> None:
        gate = PriorityGate()
        await gate.acquire(low=False, timeout=WAIT_SEC)
        with pytest.raises(asyncio.TimeoutError):
            await gate.acquire(low=False, timeout=SHORT_SEC)
        gate.release()
        await gate.acquire(low=True, timeout=SHORT_SEC)

    asyncio.run(scenario())


def test_cancel_at_handover_returns_slot() -> None:
    """Клиент отключился в момент передачи слота: слот не теряется."""

    async def scenario() -> None:
        gate = PriorityGate()
        await gate.acquire(low=False, timeout=WAIT_SEC)
        waiter = asyncio.create_task(gate.acquire(low=False, timeout=WAIT_SEC))
        await asyncio.sleep(SHORT_SEC)
        gate.release()
        waiter.cancel()
        try:
            await waiter
            gate.release()  # отмена не успела: слот получен штатно
        except asyncio.CancelledError:
            pass
        await gate.acquire(low=False, timeout=SHORT_SEC)

    asyncio.run(scenario())
