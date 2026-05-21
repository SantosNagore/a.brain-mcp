"""IDC store — queries Supabase pgvector schema `rag_idc.chunks`.

Migrated from Chroma (chromadb 0.4.x legacy format) to Supabase pgvector
with halfvec(3072) cosine similarity. The embedding model
(text-embedding-3-large @ 3072d) stays the same — only the storage backend
changed.

Schema: rag_idc.chunks
  id bigserial, chroma_id text unique, file text, company text, category text,
  date text, is_conversation bool, chunk_idx int, email_id text,
  source_kind text, source_name text, message_id text,
  content text, embedding halfvec(3072), metadata jsonb

Categories observed:
  Board & Governance | Legal | Capital Raise | Financial Reporting |
  Operations | Investor Relations | Deal & M&A | HR & Team | Conversations
"""
from __future__ import annotations

import logging
import re

import asyncpg

from ..config import CHROMA_FALLBACK_DIM, SUPABASE_DSN
from ..embeddings import embed_openai_large

logger = logging.getLogger("mcp-rag.idc")

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


# Mapping from "doc_type" intent → filename substring patterns to filter by.
LEGAL_DOC_TYPE_PATTERNS: dict[str, list[str]] = {
    "CLA":             ["CLA", "Convertible_Loan", "Convertible Loan", "ConvertibleLoan"],
    "SPA":             ["SPA", "StockPurchase", "Stock_Purchase", "Stock Purchase"],
    "SHA":             ["SHA", "Shareholders", "Shareholder_Agreement", "Shareholders_Agreement"],
    "TermSheet":       ["TermSheet", "Term_Sheet", "Term Sheet"],
    "AoA":             ["AoA", "Articles_of_Association", "Articles of Association", "Estatutos", "Bylaws", "DLA"],
    "BoardResolution": ["BoardResolution", "Board_Resolution", "BoardMinutes", "Board_Minutes", "BOD", "Board_Update", "BoardDeck"],
    "ClosingMemo":     ["ClosingMemo", "Closing_Memo", "Closing Memo"],
    "ESOP":            ["ESOP", "Option_Plan", "Stock_Option"],
    "SideLetter":      ["SideLetter", "Side_Letter", "Side Letter"],
    "WaiverLetter":    ["Waiver"],
    "InvestmentMemo":  ["InvestmentMemo", "Investment_Memo", "Investment Memo"],
}

METRIC_PATTERNS: dict[str, list[str]] = {
    "ARR":         ["ARR"],
    "MRR":         ["MRR"],
    "revenue":     ["Revenue", "Income_Statement", "IncomeStatement"],
    "EBITDA":      ["EBITDA"],
    "users":       ["Users", "MAU", "DAU", "Active_Users"],
    "GMV":         ["GMV", "Gross_Merchandise"],
    "cash":        ["Cash", "Treasury"],
    "runway":      ["Runway", "Months_Left"],
    "burn":        ["Burn", "Cash_Burn"],
    "headcount":   ["Headcount", "Employees", "Team"],
    "KPI":         ["KPI", "Metrics", "Dashboard"],
    "financials":  ["Financial", "P&L", "PnL", "Balance"],
    "BoardDeck":   ["BoardDeck", "Board_Deck", "Board_Update", "Quarterly"],
}


class IDCStore:
    name = "idc"

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    async def setup(self) -> None:
        if not SUPABASE_DSN:
            raise RuntimeError("SUPABASE_DSN not set")
        self._pool = await asyncpg.create_pool(
            SUPABASE_DSN,
            min_size=1,
            max_size=4,
            statement_cache_size=0,  # PgBouncer pooler compat
            command_timeout=30,
        )
        async with self._pool.acquire() as conn:
            count = await conn.fetchval("select count(*) from rag_idc.chunks")
        logger.info(f"IDCStore ready — {count} chunks in rag_idc.chunks")

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    async def search(
        self,
        query: str,
        k: int = 6,
        min_similarity: float = 0.05,
        company: str | None = None,
        category: str | None = None,
        category_in: list[str] | None = None,
        filename_contains: str | None = None,
        filename_contains_any: list[str] | None = None,
        exclude_conversations: bool = False,
        only_conversations: bool = False,
        prefer_recent: bool = False,
        signed_boost: bool = False,
        chronological: bool = False,
    ) -> list[dict]:
        """Semantic search with optional metadata filters and recency boost."""
        assert self._pool is not None
        emb = await embed_openai_large(query, dim=CHROMA_FALLBACK_DIM)
        emb_str = "[" + ",".join(f"{x:.6f}" for x in emb) + "]"

        # Build WHERE clauses + params
        where_parts: list[str] = []
        params: list = [emb_str]

        def add_param(value):
            params.append(value)
            return f"${len(params)}"

        if company:
            where_parts.append(f"company = {add_param(company)}")
        if category:
            where_parts.append(f"category = {add_param(category)}")
        elif category_in:
            where_parts.append(f"category = ANY({add_param(list(category_in))})")
        if exclude_conversations:
            where_parts.append("(is_conversation is null or is_conversation = false)")
        elif only_conversations:
            where_parts.append("is_conversation = true")
        if filename_contains:
            where_parts.append(f"file ilike {add_param(f'%{filename_contains}%')}")
        if filename_contains_any:
            ors = []
            for p in filename_contains_any:
                ors.append(f"file ilike {add_param(f'%{p}%')}")
            where_parts.append("(" + " or ".join(ors) + ")")

        where_sql = ("where " + " and ".join(where_parts)) if where_parts else ""
        # When filtering or boosting, fetch a wider net for re-ranking
        fetch_n = max(k * 6, 30) if (where_parts or prefer_recent) else max(k * 3, 12)

        sql = f"""
          select chroma_id, file, company, category, date, is_conversation,
                 chunk_idx, email_id, source_kind, content, metadata,
                 1 - (embedding <=> $1::halfvec) as similarity
          from rag_idc.chunks
          {where_sql}
          order by embedding <=> $1::halfvec
          limit {fetch_n}
        """

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)

        hits: list[dict] = []
        for r in rows:
            sim = float(r["similarity"])
            if sim < min_similarity:
                continue
            fname = r["file"] or ""
            hits.append({
                "source": "idc_supabase",
                "title": fname or r["chroma_id"],
                "file": fname,
                "company": r["company"],
                "category": r["category"],
                "date": r["date"] or _extract_date(fname),
                "is_conversation": r["is_conversation"],
                "content": r["content"],
                "similarity": sim,
            })

        if prefer_recent or signed_boost:
            today_year = 2026
            for h in hits:
                if prefer_recent:
                    d = h.get("date") or ""
                    m = _DATE_RE.search(d)
                    if m:
                        y = int(m.group(1))
                        age = max(0, today_year - y)
                        h["similarity"] += max(0.0, 0.15 - 0.015 * age)
                if signed_boost:
                    fl = (h.get("file") or "").lower()
                    if "_signed" in fl or "signed_" in fl or "signed." in fl or fl.endswith("signed"):
                        h["similarity"] += 0.10
                    elif "executed" in fl:
                        h["similarity"] += 0.08
                    elif "_final" in fl or "final_" in fl or fl.endswith("final.pdf") or fl.endswith("final.docx"):
                        h["similarity"] += 0.05
                    if "_draft" in fl or "draft_" in fl or "wip" in fl:
                        h["similarity"] -= 0.05
            hits.sort(key=lambda h: h["similarity"], reverse=True)

        if chronological:
            hits.sort(key=lambda h: h.get("date") or "9999-99-99")

        return hits[:k]


def _extract_date(filename: str) -> str | None:
    m = _DATE_RE.search(filename or "")
    return m.group(0) if m else None


_FAMILY_STRIP = re.compile(
    r"(?i)("
    r"\d{4}[-._]?\d{2}[-._]?\d{0,2}"
    r"|_signed|signed_|_executed|_final|final_|_draft|draft_"
    r"|_v\d+|_vfinal|_vf|_vg\d+"
    r"|_redline|_clean|_marked"
    r"|_wip|_dla|_dlap|_DRAFT\d*"
    r"|_\(\d+\)|\s*\(\d+\)"
    r"|_\d{8,}"
    r")"
)


def _filename_family(filename: str) -> str:
    if not filename:
        return ""
    base = filename.lower().rsplit("/", 1)[-1]
    parts = base.rsplit(".", 1)
    stem, ext = (parts[0], parts[1]) if len(parts) == 2 else (parts[0], "")
    stem = _FAMILY_STRIP.sub("", stem)
    stem = re.sub(r"[_\-\s]+", "_", stem).strip("_")
    return f"{stem}.{ext}" if ext else stem


def dedupe_by_family_keep_latest(hits: list[dict], extra_signed_pref: bool = True) -> list[dict]:
    def version_score(h: dict) -> tuple:
        fl = (h.get("file") or "").lower()
        signed = 3 if ("signed" in fl) else 2 if "executed" in fl else 1 if ("final" in fl and "draft" not in fl) else 0
        if "draft" in fl or "wip" in fl:
            signed = -1
        d = h.get("date") or ""
        m = _DATE_RE.search(d)
        date_key = (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)
        return (signed if extra_signed_pref else 0, date_key, h.get("similarity", 0))

    by_family: dict[str, dict] = {}
    for h in hits:
        fam = _filename_family(h.get("file") or "")
        if fam not in by_family or version_score(h) > version_score(by_family[fam]):
            by_family[fam] = h
    return sorted(by_family.values(), key=version_score, reverse=True)
