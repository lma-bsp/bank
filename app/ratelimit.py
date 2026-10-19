"""Tiny in-process token bucket. Per worker process, so the effective cap is
limit * workers. Keyed by principal (customer/api key), never by client IP alone: behind the
edge every user can look like the same address."""

import time

from fastapi import HTTPException

_buckets: dict[str, tuple[float, float]] = {}


def hit(key: str, *, limit: int, per: float = 60.0) -> None:
    now = time.monotonic()
    tokens, last = _buckets.get(key, (float(limit), now))
    tokens = min(float(limit), tokens + (now - last) * limit / per)
    if tokens < 1:
        raise HTTPException(429, "rate limited")
    _buckets[key] = (tokens - 1, now)
    if len(_buckets) > 50_000:  # bound memory by dropping the longest-idle fifth
        # (not clear(): flooding the table with throwaway keys must not reset live limits)
        for k in sorted(_buckets, key=lambda k: _buckets[k][1])[: len(_buckets) // 5]:
            del _buckets[k]
