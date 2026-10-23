"""Singleton background worker. Run as: python -m app.worker

A session-level advisory lock on a dedicated connection makes extra copies idle instead of
double-working. Every job is idempotent regardless."""

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import text

from app import db
from app.services import cards, dc_treasury, exchange_link, jobs, notes, rails, support, webhooks

log = logging.getLogger("bank.worker")
LOCK_ID = 727002
TICK = 20


async def tick() -> None:
    now = datetime.now(UTC)
    for name, fn in (
        ("poll_rails", rails.poll_rails),
        ("withdrawals", rails.process_withdrawals),
        ("webhooks", webhooks.deliver_due),
        ("expire_auths", cards.expire_auths),
        ("exchange_outbox", exchange_link.deliver_outbox),
        ("exchange_sync", exchange_link.sync),
    ):
        try:
            await fn()
        except Exception:
            log.exception("job %s failed", name)
    for name, fn in (
        ("scheduled", jobs.run_scheduled),
        ("daily", jobs.run_daily),
        ("weekly_notes", notes.run_weekly),
        ("support_autoclose", support.run_autoclose),
    ):
        try:
            async with db.engine.begin() as conn:
                await fn(conn, now)
        except Exception:
            log.exception("job %s failed", name)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    await db.apply_migrations()
    if dc_treasury.register_if_configured():
        log.info("DC Treasury rail enabled")
    async with db.engine.connect() as lock_conn:
        while True:
            got = (
                await lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})
            ).scalar()
            await lock_conn.commit()
            if got:
                break
            await asyncio.sleep(TICK)
        log.info("worker holds the lock")
        while True:
            await tick()
            await asyncio.sleep(TICK)


if __name__ == "__main__":
    asyncio.run(main())
