"""Three-tier rate limiting.

  1. Per-user burst:    sliding 60s window, default 30 req/min
  2. Per-user daily:    resets at UTC midnight, default 1000 req/day
  3. Global daily:      circuit breaker for the whole server, default 10000/day

Why three tiers (and not just one):
  - Burst stops tight loops fast — an agent that fires 100 calls in 5s hits the
    minute cap before it can run up cost.
  - Daily quota protects against slow, sustained abuse that wouldn't trigger burst.
  - Global cap protects you if someone leaks their invitation token publicly and
    multiple bots use it before you can revoke.

Counters live in memory (lost on restart, which is fine — caps reset). User
identity comes from the JWT `sub` claim that MCPBearerAuth sets on the request.

On limit hit: return 429 with a `Retry-After` header. The MCP client / LLM
typically interprets that as a transient error and stops looping.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timezone
from threading import Lock

from .config import (
    RL_GLOBAL_PER_DAY,
    RL_PER_DAY,
    RL_PER_MIN,
)

logger = logging.getLogger("mcp-rag.rate_limit")

_lock = Lock()
_burst: dict[str, deque[float]] = {}        # user → timestamps in last 60s
_daily: dict[str, tuple[str, int]] = {}     # user → (yyyy-mm-dd UTC, count)
_global: tuple[str, int] = ("", 0)          # (yyyy-mm-dd UTC, count)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def check(user: str) -> tuple[bool, str, int]:
    """Returns (allowed, reason, retry_after_seconds).

    `reason` is empty if allowed; otherwise one of: 'burst', 'daily', 'global'.
    `retry_after_seconds` is suggested wait time on 429.
    """
    global _global
    now = time.time()
    today = _today()

    with _lock:
        # 1) Burst — drop timestamps older than 60s.
        q = _burst.setdefault(user, deque())
        cutoff = now - 60
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= RL_PER_MIN:
            retry = max(1, int(60 - (now - q[0])))
            return False, "burst", retry

        # 2) Per-user daily — reset on new UTC day.
        day, count = _daily.get(user, ("", 0))
        if day != today:
            day, count = today, 0
        if count >= RL_PER_DAY:
            return False, "daily", 3600  # check again in an hour
        # 3) Global daily.
        gday, gcount = _global
        if gday != today:
            gday, gcount = today, 0
        if gcount >= RL_GLOBAL_PER_DAY:
            return False, "global", 3600

        # All checks passed — commit.
        q.append(now)
        _daily[user] = (today, count + 1)
        _global = (gday, gcount + 1)
        return True, "", 0


def usage_snapshot() -> dict:
    """For /healthz or a future admin endpoint. Not exposed yet."""
    with _lock:
        return {
            "global": {"day": _global[0], "count": _global[1], "limit": RL_GLOBAL_PER_DAY},
            "users": {
                u: {
                    "burst_last_60s": len(_burst.get(u, ())),
                    "burst_limit": RL_PER_MIN,
                    "today": d[0],
                    "today_count": d[1],
                    "daily_limit": RL_PER_DAY,
                }
                for u, d in _daily.items()
            },
        }
