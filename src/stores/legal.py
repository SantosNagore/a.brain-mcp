"""Legal store — queries themis pgvector.

Two tables, two embedding models:
  - chunks        (UK case, 384d, all-MiniLM-L6-v2)         — 49k rows
  - chunks_inbox  (RAG inbox, 1536d, text-embedding-3-small) — populated by rag-ingest
"""
from __future__ import annotations

import logging

import asyncpg
from pgvector.asyncpg import register_vector

from ..config import LEGAL_PG_DSN
from ..embeddings import embed_minilm, embed_openai_small

logger = logging.getLogger("mcp-rag.legal")


class LegalStore:
    name = "legal"

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    async def setup(self) -> None:
        if not LEGAL_PG_DSN:
            raise RuntimeError("LEGAL_PG_DSN not set")
        self._pool = await asyncpg.create_pool(
            LEGAL_PG_DSN, min_size=1, max_size=4, init=self._init_conn
        )
        logger.info("LegalStore ready")

    @staticmethod
    async def _init_conn(conn: asyncpg.Connection) -> None:
        await register_vector(conn)

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def search(
        self,
        query: str,
        k: int = 6,
        min_similarity: float = 0.05,
        doc_type: str | None = None,
        party: str | None = None,
        after_date: str | None = None,
        before_date: str | None = None,
        prefer_recent: bool = False,
    ) -> list[dict]:
        assert self._pool is not None

        emb_uk = await embed_minilm(query)
        emb_inbox = await embed_openai_small(query)

        # Build dynamic WHERE for UK case (postgres). Inbox table doesn't have
        # the same fields, so the filters apply mostly to UK case.
        uk_clauses, uk_params = ["TRUE"], [emb_uk]
        if doc_type:
            uk_clauses.append(f"c.doc_type = ${len(uk_params)+1}")
            uk_params.append(doc_type)
        if party:
            uk_clauses.append(f"c.party = ${len(uk_params)+1}")
            uk_params.append(party)
        if after_date:
            uk_clauses.append(f"c.date_created >= ${len(uk_params)+1}")
            uk_params.append(after_date)
        if before_date:
            uk_clauses.append(f"c.date_created <= ${len(uk_params)+1}")
            uk_params.append(before_date)
        uk_where = " AND ".join(uk_clauses)
        fetch_n = max(k * 3, 12) if (doc_type or party or after_date or before_date or prefer_recent) else k
        uk_params.append(fetch_n)

        async with self._pool.acquire() as conn:
            uk_rows = await conn.fetch(
                f"""
                SELECT 'uk_case' AS source,
                       d.title       AS title,
                       d.source_file AS file,
                       c.doc_type    AS doc_type,
                       c.party       AS party,
                       c.date_created AS date,
                       c.chunk_text  AS content,
                       1 - (c.embedding <=> $1) AS similarity
                FROM chunks c
                LEFT JOIN documents d ON d.id = c.document_id
                WHERE {uk_where}
                ORDER BY c.embedding <=> $1
                LIMIT ${len(uk_params)}
                """,
                *uk_params,
            )

            # Inbox: only filter on date if provided (best-effort).
            inbox_clauses, inbox_params = ["TRUE"], [emb_inbox]
            if after_date:
                inbox_clauses.append(f"received_at >= ${len(inbox_params)+1}")
                inbox_params.append(after_date)
            if before_date:
                inbox_clauses.append(f"received_at <= ${len(inbox_params)+1}")
                inbox_params.append(before_date)
            inbox_where = " AND ".join(inbox_clauses)
            inbox_params.append(k)

            inbox_rows = await conn.fetch(
                f"""
                SELECT 'inbox' AS source,
                       subject       AS title,
                       source_name   AS file,
                       source_kind   AS doc_type,
                       from_addr     AS party,
                       received_at   AS date,
                       content       AS content,
                       1 - (embedding <=> $1) AS similarity
                FROM chunks_inbox
                WHERE {inbox_where}
                ORDER BY embedding <=> $1
                LIMIT ${len(inbox_params)}
                """,
                *inbox_params,
            )

        merged = [dict(r) for r in (*uk_rows, *inbox_rows) if r["similarity"] >= min_similarity]

        if prefer_recent:
            today_year = 2026
            for h in merged:
                d = h.get("date")
                if d is None:
                    continue
                y = d.year if hasattr(d, "year") else None
                if y is None:
                    continue
                age = max(0, today_year - y)
                h["similarity"] += max(0.0, 0.15 - 0.015 * age)

        merged.sort(key=lambda r: r["similarity"], reverse=True)
        return merged[:k]
