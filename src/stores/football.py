"""Football store — queries Supabase pgvector schema `rag_football`.

Migrated from santos_v5 local pgvector to Supabase pgvector. Same two
embedding models, same dimensions:
  - rag_football.sports_chunks   (13k rows, 2000d, text-embedding-3-large @ dim=2000)
  - rag_football.inbox_chunks    (rag-ingest output, 1536d, text-embedding-3-small)
"""
from __future__ import annotations

import logging

import asyncpg

from ..config import SUPABASE_DSN
from ..embeddings import embed_openai_large, embed_openai_small

logger = logging.getLogger("mcp-rag.football")


class FootballStore:
    name = "football"

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    async def setup(self) -> None:
        if not SUPABASE_DSN:
            raise RuntimeError("SUPABASE_DSN not set")
        self._pool = await asyncpg.create_pool(
            SUPABASE_DSN,
            min_size=1,
            max_size=4,
            statement_cache_size=0,
            command_timeout=30,
        )
        async with self._pool.acquire() as conn:
            sports = await conn.fetchval("select count(*) from rag_football.sports_chunks")
            inbox = await conn.fetchval("select count(*) from rag_football.inbox_chunks")
        logger.info(f"FootballStore ready — sports={sports}, inbox={inbox}")

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def search(self, query: str, k: int = 6, min_similarity: float = 0.05) -> list[dict]:
        assert self._pool is not None

        emb_sports = await embed_openai_large(query, dim=2000)
        emb_inbox = await embed_openai_small(query)

        emb_sports_str = "[" + ",".join(f"{x:.6f}" for x in emb_sports) + "]"
        emb_inbox_str = "[" + ",".join(f"{x:.6f}" for x in emb_inbox) + "]"

        async with self._pool.acquire() as conn:
            sports_rows = await conn.fetch(
                """
                SELECT 'sports_legacy' AS source,
                       d.filename       AS title,
                       d.filepath       AS file,
                       c.page_number    AS page,
                       c.sheet_name     AS sheet,
                       c.content        AS content,
                       1 - (c.embedding <=> $1::vector) AS similarity
                FROM rag_football.sports_chunks c
                LEFT JOIN rag_football.sports_documents d ON d.id = c.document_id
                WHERE c.embedding IS NOT NULL
                ORDER BY c.embedding <=> $1::vector
                LIMIT $2
                """,
                emb_sports_str, k,
            )

            inbox_rows = await conn.fetch(
                """
                SELECT 'inbox' AS source,
                       subject     AS title,
                       source_name AS file,
                       NULL::int   AS page,
                       NULL::text  AS sheet,
                       content     AS content,
                       1 - (embedding <=> $1::vector) AS similarity
                FROM rag_football.inbox_chunks
                ORDER BY embedding <=> $1::vector
                LIMIT $2
                """,
                emb_inbox_str, k,
            )

        merged = [dict(r) for r in (*sports_rows, *inbox_rows) if r["similarity"] >= min_similarity]
        merged.sort(key=lambda r: r["similarity"], reverse=True)
        return merged[:k]
