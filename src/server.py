"""A.brain MCP server.

Exposes RAG tools per domain. Each tool fans out across the domain's tables
(inbox + legacy), embeds the query with the right model, and returns merged
top-k chunks ranked by cosine similarity.

Tools:
  search_football(query, k=6) → santos_v5.sports_chunks + santos_v5.football_inbox_chunks
  search_idc(query, k=6)      → Chroma collection idcv_fund_intelligence

The UK legal case is intentionally NOT exposed — that corpus is confidential
and only accessible to Santos directly.

Transport: streamable-http on $PORT (default 8650). OAuth 2.1 + PKCE gates
/mcp; identity is Microsoft Entra ID (see src/oauth.py).
"""
from __future__ import annotations

import logging

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

import re
import time

from . import oauth, rate_limit, usage
from .config import HOST, LOG_LEVEL, PORT, PUBLIC_URL
from .stores import FootballStore, IDCStore, SupabaseStore

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mcp-rag")

# Allow the public host (Cloudflare → mcp.psn365.fit) in the SDK's anti-rebinding
# check. Without this, requests with Host: mcp.psn365.fit get 421 Misdirected Request.
_public_host = PUBLIC_URL.split("://", 1)[-1].rstrip("/")
mcp = FastMCP(
    "A.brain",
    website_url=PUBLIC_URL,
    icons=[Icon(src=f"{PUBLIC_URL}/logo.png", mimeType="image/png", sizes=["512x512"])],
    instructions=(
        "A.brain exposes IDC Ventures' research data across Chroma (deal "
        "documents), pgvector (football), and Supabase (structured deals, "
        "funds, valuations, cap tables).\n\n"

        "# Citation rule — NON-NEGOTIABLE\n"
        "Every factual claim must cite its source INLINE, in this format: "
        "`(source: <file or source_file>)`. "
        "For search_idc / search_football chunks, cite the `file` field of "
        "each chunk used. For get_company_*, get_fund_*, query_supabase, "
        "cite the `source_file` or `source` field. "
        "If a fact has no citable source field in any tool response, say "
        "explicitly \"I don't have a source for that\" — do NOT state the "
        "fact. Never fabricate file names, dates, numbers, or quotes.\n\n"

        "# Multi-source synthesis — DEFAULT BEHAVIOR, not just a fallback\n"
        "Structured data (Supabase) is one snapshot. The same fact almost "
        "always has additional context in legal docs, board resolutions, "
        "term sheets, or email threads. ALWAYS triangulate — never answer "
        "from a single tool unless the user explicitly asked for a "
        "one-shot lookup (e.g. \"just the number, no context\").\n\n"

        "Standard pattern for ANY factual question about a portfolio company "
        "(valuation, cap table, holding, ESOP, person, transaction, round, "
        "agreement, position):\n"
        "  1. STRUCTURED — get_company / get_company_valuation / "
        "get_company_cap_table / get_fund_position / list_companies "
        "(whichever fits). Returns the numbers + a `source_file`.\n"
        "  2. LEGAL/BOARD — search_idc(company=<X>, "
        "category_in=[\"Legal\",\"Board & Governance\",\"Capital Raise\"], "
        "exclude_conversations=True, prefer_recent=True, signed_boost=True, "
        "dedupe_versions=True, query=<topic>) — what do the signed docs say.\n"
        "  3. CONVERSATIONS — search_idc(company=<X>, "
        "only_conversations=True, prefer_recent=True, query=<topic>) — "
        "context from email threads (intent, negotiations, side commitments).\n"
        "  4. FINANCIAL/REPORTING (when relevant) — search_idc(company=<X>, "
        "category_in=[\"Financial Reporting\",\"Investor Relations\","
        "\"Operations\"], exclude_conversations=True, prefer_recent=True).\n"
        "Run steps 1+2+3 by default. Skip a step only if obviously irrelevant "
        "(e.g. \"who's the CEO of X\" doesn't need legal docs).\n\n"

        "Synthesis format — show the triangulation, don't hide it:\n"
        "  \"Per Supabase (source: <source_file>): <fact>. \n"
        "   The latest signed <doc-type> (source: <file>) corroborates / "
        "amends this: <quote-or-summary>. \n"
        "   Email thread <date> (source: <file>) adds context: "
        "<color/intent>.\"\n"
        "If sources disagree, FLAG it explicitly: \"Supabase says X but the "
        "<doc> dated <date> shows Y — worth verifying.\"\n"
        "If a search step returns nothing relevant, say so: \"Checked legal "
        "docs — no recent mention.\" Empty results are still data.\n\n"

        "# Recency rule\n"
        "For cap-table / SHA / SPA / Term Sheet / AoA queries always pass "
        "`prefer_recent=True` and `dedupe_versions=True` on search_idc to "
        "surface the latest signed version. Cap tables before 2024 are stale.\n\n"

        "# When the structured answer is incomplete, guide — don't decide\n"
        "If results are sparse or ambiguous, surface the FILES the user "
        "should check themselves rather than committing to a single "
        "interpretation. Example: \"I see <fact> in <file.pdf>, but you "
        "should cross-check against <other_file.xlsx> which is more recent.\"\n"
        "It is better to say \"the data points to X but I'd verify against "
        "<file>\" than to claim certainty you cannot source."
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[_public_host, "127.0.0.1", "localhost", f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
        allowed_origins=[PUBLIC_URL, "https://claude.ai", "https://*.claude.ai"],
    ),
)

_football: FootballStore | None = None
_idc: IDCStore | None = None
_supabase: SupabaseStore | None = None


async def _get_football() -> FootballStore:
    global _football
    if _football is None:
        s = FootballStore()
        await s.setup()
        _football = s
    return _football


async def _get_idc() -> IDCStore:
    global _idc
    if _idc is None:
        s = IDCStore()
        await s.setup()
        _idc = s
    return _idc


async def _get_supabase() -> SupabaseStore:
    global _supabase
    if _supabase is None:
        s = SupabaseStore()
        await s.setup()
        _supabase = s
    return _supabase


@mcp.tool()
async def search_football(query: str, k: int = 6, min_similarity: float = 0.05) -> list[dict]:
    """Search the football/sports corpus (sports_chunks legacy + RAG inbox tagged [RAG:FOOTBALL]).

    Returns chunks with cosine similarity >= `min_similarity`, ranked desc, up to `k`.
    Empty list means nothing relevant exists in the corpus — don't fabricate.
    Each chunk: `source` (sports_legacy|inbox), `title`, `file`, `content`, `similarity`.
    """
    t0 = time.monotonic()
    store = await _get_football()
    results = await store.search(query, k, min_similarity)
    usage.log_query(
        user=usage.current_user.get(),
        tool="search_football",
        query=query, k=k, results=len(results),
        filters={"min_similarity": min_similarity if min_similarity != 0.05 else None},
        ms=int((time.monotonic() - t0) * 1000),
    )
    return results


@mcp.tool()
async def search_idc(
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
    dedupe_versions: bool = False,
    chronological: bool = False,
) -> list[dict]:
    """Search the IDC Ventures portfolio corpus (Chroma, ~830k chunks).

    Returns up to `k` chunks (company, category, date, file, is_conversation,
    content, similarity). Empty list = nothing relevant; do not fabricate.

    NUMBERS COME FROM SUPABASE, NOT FROM HERE. For valuations, cap-table
    ownership, share counts, fund positions — use get_company_valuation /
    get_company_cap_table / get_fund_position. Use THIS tool for: signed
    legal docs, narrative context, deal history, metric timelines, email
    threads, cross-doc synthesis.

    FILTERS:
      company: portfolio company exact-name match (case-sensitive metadata).
        Examples: "Coru", "CookUnity", "RecargaPay", "TAIV", "SuperSim",
        "Boatsetter", "Hastee", "Leal", "Lunar", "Kodit", "Kodit Finland",
        "Tomorrow", "Fuel", "K50", "sports", "Bob W", "BattleFace",
        "Novopayments", "GoTrendier", "Fondeadora", "Marco", etc.

      category | category_in: filter by curated category. category is single;
        category_in accepts a list. Values: "Board & Governance", "Legal",
        "Capital Raise", "Financial Reporting", "Operations", "Investor
        Relations", "Deal & M&A", "HR & Team", "Conversations", "_conversations".

      filename_contains | filename_contains_any: case-insensitive substring of
        filename. Single string or list of alternatives (OR-matched).

      exclude_conversations | only_conversations: scope to documents-only
        (legal/financial/etc) vs email-threads-only. Mutually exclusive.

      prefer_recent: re-rank to favor newer dates (small boost, caps at 0.15).
        Use for "latest / current / most updated / this year".

      signed_boost: boost filenames containing SIGNED/EXECUTED/FINAL above
        DRAFT/REDLINE/WIP. Use for legal-doc queries.

      dedupe_versions: collapse near-duplicate versions of the same document
        family (strip dates+version markers, keep one per family by
        signed>executed>final>others, tie-break newest+highest-sim). Use
        when you want THE current SHA/CLA/etc not all drafts.

      chronological: sort the FINAL results by date ASC (oldest → newest)
        instead of by similarity. Use for "evolution" queries — board
        decks over time, valuation history, ARR trajectory, how the cap
        table changed across rounds. Combine with category_in=["Board &
        Governance"] + dedupe_versions=True + k=20 to read the timeline.

    COMMON PATTERNS (use these recipes; tune from there):

      # Latest signed SHA / CLA / SPA / Term Sheet / Articles for a company:
      search_idc("SHA signed executed", company="Coru",
                 category_in=["Legal","Capital Raise","Board & Governance"],
                 filename_contains_any=["SHA","Shareholders"],
                 exclude_conversations=True, prefer_recent=True,
                 signed_boost=True, dedupe_versions=True, min_similarity=-1)

      # Email threads about a topic (no documents, only conversation chunks):
      search_idc("valuation discussion", company="Coru",
                 only_conversations=True, prefer_recent=True, min_similarity=-1)

      # Metric history / KPI timeline (returns ordered chronologically):
      search_idc("ARR revenue quarterly", company="Bankingly",
                 category_in=["Financial Reporting","Operations","Investor Relations"],
                 filename_contains_any=["ARR","Revenue","KPI","Financial"],
                 exclude_conversations=True, min_similarity=-1)
      # Sort the returned hits by `date` ASC in your follow-up logic.

      # Articles of Association (current version) for a company:
      search_idc("articles of association estatutos", company="Coru",
                 category_in=["Legal","Board & Governance"],
                 filename_contains_any=["AoA","Estatutos","Bylaws","Articles"],
                 exclude_conversations=True, prefer_recent=True,
                 signed_boost=True, dedupe_versions=True, min_similarity=-1)

    FALLBACK when 0 hits: progressively relax — drop filename_contains_any
    first, then category_in, then exclude_conversations, then min_similarity
    to 0 / -0.1. Don't loop more than 2-3 attempts before telling the user.
    """
    from .stores.idc import dedupe_by_family_keep_latest
    t0 = time.monotonic()
    store = await _get_idc()
    over_fetch = k * 4 if dedupe_versions else k
    results = await store.search(
        query, over_fetch, min_similarity,
        company=company,
        category=category,
        category_in=category_in,
        filename_contains=filename_contains,
        filename_contains_any=filename_contains_any,
        exclude_conversations=exclude_conversations,
        only_conversations=only_conversations,
        prefer_recent=prefer_recent,
        signed_boost=signed_boost,
        chronological=chronological,
    )
    if dedupe_versions:
        results = dedupe_by_family_keep_latest(results, extra_signed_pref=signed_boost)
        if chronological:
            results.sort(key=lambda h: h.get("date") or "9999-99-99")
    results = results[:k]
    usage.log_query(
        user=usage.current_user.get(),
        tool="search_idc",
        query=query, k=k, results=len(results),
        filters={
            "company": company, "category": category, "category_in": category_in,
            "filename_contains": filename_contains,
            "filename_contains_any": filename_contains_any,
            "exclude_conversations": exclude_conversations,
            "only_conversations": only_conversations,
            "prefer_recent": prefer_recent,
            "signed_boost": signed_boost,
            "dedupe_versions": dedupe_versions,
            "chronological": chronological,
        },
        ms=int((time.monotonic() - t0) * 1000),
    )
    return results


# ─── Supabase tools — AUTHORITATIVE structured data ─────────────────────────
#
# Rule of thumb in every docstring: numbers/facts come from these tools.
# RAG (search_idc/legal/football) is for narrative context only. On any
# conflict, Supabase wins — cite the `source` and `as_of` field.


@mcp.tool()
async def get_company(name: str) -> dict | None:
    """Resolve a company name (or alias) to its canonical record.

    Use this FIRST before any other Supabase tool — they all key off the
    canonical `company_id`. Matches case-insensitive against `startup_name`,
    `aliases`, and `legal_name`. Returns the best single match or null.

    Examples:
      get_company("Coru")
      get_company("RecargaPay")
      get_company("cookunity")    # case-insensitive
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.get_company(name)
    usage.log_query(
        user=usage.current_user.get(), tool="get_company",
        query=name, k=1, results=1 if result else 0,
        filters={}, ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def get_company_valuation(
    name: str,
    quarter: str | None = None,
    include_methodology: bool = False,
) -> dict:
    """AUTHORITATIVE valuation for a portfolio company.

    Returns the most recent quarterly valuation (or for `quarter='2025-Q4'`),
    plus last 8 quarters of history. Numbers come from audited
    `public.valuations`. ALWAYS prefer this over `search_idc` for valuation
    amounts, methods, or dates.

    Returns: company, quarter, valuation_date, final_valuation_usd,
    valuation_method, series_name, last_round_date, round_valuation_usd,
    kpi_valuation_usd, quarter_highlights, status, source, history[].

    Set `include_methodology=True` to also receive `methodology` with the
    valuation_multiples (financial metric × multiple × haircut) and
    valuation_comps (public/private comps) that produced the number. Use
    when the user asks "how was X valued / what multiple / which comps".

    `staleness_warnings` (list, may be null) flags any of:
      - document_source >12 months old
      - last_round_date >18 months old AND method is round-based
      - unchanged_quarters: same final_valuation_usd for N quarters

    When `staleness_warnings` is non-empty, `rag_fallback_suggested` gives
    a search_idc query to run in parallel. Report the audited number AS THE
    PRIMARY ANSWER, surface RAG context, and FLAG conflicts — don't pick one
    silently.
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.get_company_valuation(name, quarter)
    if include_methodology and not result.get("error"):
        m = await store.get_valuation_methodology(name, quarter)
        result["methodology"] = {
            "valuation_method": m.get("valuation_method"),
            "multiples": m.get("multiples", []),
            "comps": m.get("comps", []),
            "other_methods": m.get("other_methods", []),
        }
    usage.log_query(
        user=usage.current_user.get(), tool="get_company_valuation",
        query=name, k=1,
        results=0 if result.get("error") else 1,
        filters={"quarter": quarter, "include_methodology": include_methodology},
        ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def get_company_cap_table(name: str) -> dict:
    """AUTHORITATIVE current cap table for a portfolio company.

    Returns the most recent cap table (preferring rows flagged `is_current=true`)
    with all shareholders ordered by fully-diluted ownership %, and the list
    of share classes. IDC entities are flagged with `is_idc_entity=true`.

    Use this for any question about ownership, shareholders, share classes,
    or who owns what % of a company. Prefer over `search_idc` for hard
    numbers — RAG cap tables may be stale.

    Returns: company, cap_table_date, is_current, source_file,
    staleness_warning, shareholders[], share_classes[], source.

    WHEN STALE (source file >24 months old):
      - `shareholders` and `share_classes` are returned EMPTY by design
      - `rag_fallback_required: true` is set
      - `rag_chunks` is populated INLINE with the latest cap-table content
        pulled from the document corpus (no chained call needed)
      - `rag_chunks_instruction` explains exactly how to use them

    MANDATORY behaviour when rag_fallback_required is true:
      1. ANSWER FROM `rag_chunks` — these are chunks from the most recent
         cap-table XLSX/PDF in the corpus. Cite the `file` field of each.
      2. DO NOT cite shareholders[] (empty by design).
      3. DO NOT call query_supabase against cap_table_shareholders,
         cap_table_holdings, or cap_table_classes for this company —
         those rows are the SAME stale data and bypass this safety.
      4. DO NOT cite share counts from memory or prior conversations.
      5. If rag_chunks is empty, say "no current cap table available"
         instead of fabricating from the stale row.
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    idc = await _get_idc()  # pass to enable auto-RAG-fallback when stale
    result = await store.get_company_cap_table(name, idc_store=idc)
    usage.log_query(
        user=usage.current_user.get(), tool="get_company_cap_table",
        query=name, k=1,
        results=len(result.get("shareholders", [])) or len(result.get("rag_chunks", [])),
        filters={}, ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def get_fund_position(name: str, fund: str | None = None) -> dict:
    """AUTHORITATIVE fund-level position in a portfolio company.

    Returns the fund's actual holdings (shares held, cost basis paid, current
    valuation, realized gains, entry & current PPS) per fund × quarter. Use
    `fund="IDCV Fund II"` (substring match) to scope to a specific fund;
    otherwise returns positions across all funds the company appears in.

    `positions_by_fund_latest` gives one row per fund (the latest quarter).
    `all_quarters` returns the full timeline if you need history.

    Source: `asset_valuations` joined with `fund_investments` + `funds`.
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.get_fund_position(name, fund)
    usage.log_query(
        user=usage.current_user.get(), tool="get_fund_position",
        query=name, k=1,
        results=len(result.get("positions_by_fund_latest", [])),
        filters={"fund": fund}, ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def list_companies(
    query: str | None = None,
    status: str | None = None,
    industry: str | None = None,
    country: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Browse the portfolio — list / filter companies.

    Use when the user asks "what companies does IDC have in X" or "show me
    active fintech investments in LatAm" etc. Filters:
      - query: substring of startup_name / aliases / legal_name
      - status: e.g. "Active", "Realized", "Written-off"
      - industry: substring match (e.g. "fintech")
      - country: ISO 2-letter (e.g. "AR", "MX", "BR")
      - limit: 1..200 (default 50)

    Returns short rows (id, startup_name, status, industry, country, region,
    ceo_name, investment_type, verticals, url). For full details on one
    company, follow up with `get_company(name)`.
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.list_companies(query, status, industry, country, limit)
    usage.log_query(
        user=usage.current_user.get(), tool="list_companies",
        query=query or "", k=limit, results=len(result),
        filters={"status": status, "industry": industry, "country": country},
        ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def get_fund_overview(fund_name: str, period: str | None = None) -> dict:
    """Fund-level overview: identity, latest revaluation snapshot, and aggregate
    metrics across all positions. AUTHORITATIVE.

    Returns:
      - fund: id, name, legal_name, commitment, fund_size, currency, vintage, strategy
      - latest_snapshot: closing_book_value_usd, revaluation_multiple,
        wired_to_date_usd, pending_usd, distributions, etc. for the latest period
      - aggregate: n_companies, n_active_tranches, total_cost_usd, total_fv_usd,
        total_proceeds_usd, moic
      - top_positions: top 15 companies by current FV in this fund

    Filter by fund name substring (e.g. "Copenhagen VC Fund II", "Fund I",
    "IDCV Fund III"). Specify `period="2026-Q1"` for a specific quarter.

    Use this for questions like "how is Fund II doing", "total deployed vs
    committed", "what's the fund MOIC", "top positions of Fund X".
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.get_fund_overview(fund_name, period)
    usage.log_query(
        user=usage.current_user.get(), tool="get_fund_overview",
        query=fund_name, k=1,
        results=0 if result.get("error") else 1,
        filters={"period": period}, ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def get_fund_transactions(
    company: str | None = None,
    fund: str | None = None,
    limit: int = 100,
) -> dict:
    """Lists capital movements (wires, capital calls, repayments) from
    `fund_transactions`. AUTHORITATIVE — actual money moved.

    Filters:
      - company: name of portfolio company (uses get_company resolution)
      - fund: substring of fund entity_name (e.g. "Fund II", "Copenhagen")
      - limit: 1..500 (default 100)

    Returns rows ordered by transaction_date DESC. Each row has:
    transaction_date, amount_usd, amount_local, currency, fx_rate, status,
    notes, quarter, company_name, fund_name, round_name, series_category.

    Use this for "show me all wires to RecargaPay", "what did Fund II pay
    out in Q4 2025", "history of payments to CookUnity".
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.get_fund_transactions(company, fund, limit)
    usage.log_query(
        user=usage.current_user.get(), tool="get_fund_transactions",
        query=company or fund or "all", k=limit,
        results=result.get("row_count", 0),
        filters={"company": company, "fund": fund},
        ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def list_lps(
    fund: str | None = None,
    investor_name: str | None = None,
    limit: int = 200,
) -> dict:
    """List Limited Partners (LPs) and their commitments per fund vehicle.

    AUTHORITATIVE source: `investor_commitments` joined with `investors`
    and `entities` (the fund vehicle). Returns each LP's:
    investor name, investor_type, country, lp_classification, fund_entity,
    total_commitment, lp_commitment, gp_commitment, currency,
    capital_called, pct_called, onboarded_date, comment.

    Filters:
      - fund: substring of fund vehicle name (e.g. "Fund II", "Copenhagen")
      - investor_name: substring of LP company name
      - limit: 1..500

    Use for "who are the LPs of Fund II", "what's <investor>'s commitment",
    "how much capital has been called from <investor>".
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.list_lps(fund, investor_name, limit)
    usage.log_query(
        user=usage.current_user.get(), tool="list_lps",
        query=fund or investor_name or "all", k=limit,
        results=result.get("row_count", 0),
        filters={"fund": fund, "investor_name": investor_name},
        ms=int((time.monotonic() - t0) * 1000),
    )
    return result


@mcp.tool()
async def query_supabase(sql: str, max_rows: int = 100) -> dict:
    # Note for AI: this docstring intentionally warns up-front about stale tables.
    """Run a read-only SQL query on the Supabase Postgres. Use ONLY for queries
    that don't fit a specialized tool. ⚠️ DO NOT use as a fallback when a
    specialized tool returned stale/empty data — those tools have safety
    logic (staleness warnings, auto-RAG-fallback) that raw SQL bypasses.

    KNOWN-STALE TABLES — do not cite directly:
      - cap_table_shareholders / cap_table_holdings / cap_table_classes /
        cap_tables: many rows backed by 2022-era source files. For cap-table
        questions ALWAYS call get_company_cap_table; it auto-falls back to
        RAG (`rag_chunks` field) when source is stale. Do not SELECT from
        cap_table_* tables as a workaround.
      - valuations: some rows have document_source >12 months old.
        get_company_valuation surfaces this via staleness_warnings.

    Safety rails:

      - SELECT / WITH only — rejects INSERT, UPDATE, DELETE, DDL, etc.
      - Single-statement only (no `;`-separated chains)
      - Auto-wrapped with `LIMIT max_rows` (cap 500)
      - Server-side statement_timeout 10s

    The schema has tables like: companies, valuations, asset_valuations,
    cap_tables, cap_table_holdings, cap_table_shareholders, cap_table_classes,
    company_financial_lines, company_financial_periods, funds,
    fund_investments, fund_transactions, fund_valuations, investors,
    investor_commitments, document_chunks. Call `get_company`,
    `get_company_valuation`, `get_company_cap_table`, `get_fund_position`,
    `list_companies` first — they're easier and pre-shaped for common
    questions. Reach for this tool for aggregates, joins not covered above,
    or rare schemas.

    Returns: {rows: [...], row_count: N, sql: "...", source: "supabase:query_sql"}
    or {error: "..."} on rejection.
    """
    t0 = time.monotonic()
    store = await _get_supabase()
    result = await store.query_sql(sql, max_rows)
    usage.log_query(
        user=usage.current_user.get(), tool="query_supabase",
        query=sql, k=max_rows,
        results=result.get("row_count", 0),
        filters={}, ms=int((time.monotonic() - t0) * 1000),
    )
    return result


class MCPBearerAuth(BaseHTTPMiddleware):
    """Validates Bearer tokens only on the /mcp path.

    Public paths (/.well-known/*, /authorize, /token, /register) pass through.
    On 401 we return the WWW-Authenticate header so the Claude app knows where
    the auth server is (per RFC 9728).
    """

    async def dispatch(self, request, call_next):
        path = request.url.path
        if not path.startswith("/mcp"):
            return await call_next(request)

        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return self._unauth("missing bearer token")
        token = auth.split(None, 1)[1].strip()
        payload = oauth.validate_bearer(token)
        if not payload:
            return self._unauth("invalid or expired token")

        user = payload.get("sub") or "unknown"
        allowed, reason, retry = rate_limit.check(user)
        if not allowed:
            logger.warning(f"rate-limit hit: user={user} tier={reason} retry_after={retry}s")
            return JSONResponse(
                {"error": "rate_limited", "tier": reason, "retry_after_seconds": retry},
                status_code=429,
                headers={"Retry-After": str(retry)},
            )

        request.scope["user"] = user
        token = usage.current_user.set(user)
        try:
            return await call_next(request)
        finally:
            usage.current_user.reset(token)

    def _unauth(self, detail: str) -> JSONResponse:
        return JSONResponse(
            {"error": "unauthorized", "detail": detail},
            status_code=401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer realm="mcp", '
                    f'resource_metadata="{PUBLIC_URL}/.well-known/oauth-protected-resource"'
                ),
            },
        )


async def serve_logo(request):
    return FileResponse("/app/src/static/logo.png", media_type="image/png")


def main() -> None:
    app = mcp.streamable_http_app()

    # Mount OAuth routes + the logo on the same app.
    for route in oauth.routes():
        app.router.routes.append(route)
    # Serve the logo at every path a client might try (favicon, apple-touch-icon,
    # /icon.png) so Claude's connector card picks it up regardless of which it queries.
    for path in ("/logo.png", "/favicon.ico", "/favicon.png", "/icon.png", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
        app.router.routes.append(Route(path, serve_logo, methods=["GET"]))

    # Insert bearer auth middleware (only enforces on /mcp paths).
    app.user_middleware.insert(0, Middleware(MCPBearerAuth))
    app.middleware_stack = app.build_middleware_stack()

    logger.info(f"A.brain MCP listening on {HOST}:{PORT}  (public={PUBLIC_URL})")
    uvicorn.run(app, host=HOST, port=PORT, log_level=LOG_LEVEL.lower())


if __name__ == "__main__":
    main()
