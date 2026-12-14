"""Celery worker entrypoint that closes card checkouts left open past their deadline."""

import asyncio

from app.core.database import engine
from app.services.payments.attempt_expiry import expire_lapsed_payment_attempts_once


async def _expire_lapsed_payment_attempts_tick() -> dict[str, int]:
    """Run one bounded expiry pass and dispose engine before event loop closes."""
    try:
        return await expire_lapsed_payment_attempts_once()
    finally:
        await engine.dispose()


def expire_lapsed_payment_attempts() -> dict[str, int]:
    """Synchronous Celery boundary around one bounded async expiry pass."""
    return asyncio.run(_expire_lapsed_payment_attempts_tick())


__all__ = ["expire_lapsed_payment_attempts"]
