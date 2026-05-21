"""Per-query usage logging.

One JSONL line per tool call, written to /app/logs/usage.jsonl (mounted to
~/core/mcp-rag/logs/ on the host). Survives container restarts.

Format per line:
  {"ts":"2026-05-14T21:00:00Z","user":"alice","tool":"search_idc",
   "query":"cap table","k":6,"results":4,
   "filters":{"company":"Coru","prefer_recent":true},
   "ms":182}

Use scripts/usage to aggregate (queries-per-user, tool breakdown, latency).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("mcp-rag.usage")

# Set by MCPBearerAuth after JWT validation; read by tool wrappers.
# ContextVars propagate through asyncio, so even though the tool runs in a
# nested coroutine, it sees the value set by the middleware.
current_user: ContextVar[str] = ContextVar("current_user", default="unknown")

_LOG_DIR = Path(os.environ.get("USAGE_LOG_DIR", "/app/logs"))
_LOG_FILE = _LOG_DIR / "usage.jsonl"
_lock = threading.Lock()


def _ensure_dir() -> None:
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.warning(f"could not create usage log dir {_LOG_DIR}: {e}")


def log_query(
    user: str,
    tool: str,
    query: str,
    k: int,
    results: int,
    filters: dict,
    ms: int,
) -> None:
    """Append one usage row. Best-effort — never raises."""
    record = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "user": user or "unknown",
        "tool": tool,
        "query": (query or "")[:500],  # cap absurdly-long queries
        "k": k,
        "results": results,
        "filters": {k: v for k, v in (filters or {}).items() if v not in (None, False, "")},
        "ms": ms,
    }
    # Console log (visible in `docker logs mcp-rag`).
    logger.info(
        f"user={record['user']} tool={tool} results={results}/{k} ms={ms} "
        f"filters={record['filters']} query={record['query']!r}"
    )
    # File log (durable).
    try:
        _ensure_dir()
        with _lock, _LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning(f"failed to write usage log: {e}")


def time_call(coro_func):
    """Decorator: time an async tool call and pass ms back via the return.

    Not used currently — we instrument the tools directly in server.py instead
    because we want access to the bound `request` (for user) and the typed args.
    Kept here in case someone wants a simpler form later.
    """
    async def wrapper(*args, **kwargs):
        t0 = time.monotonic()
        r = await coro_func(*args, **kwargs)
        ms = int((time.monotonic() - t0) * 1000)
        return r, ms
    return wrapper
