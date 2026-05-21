"""Supabase / Postgres store — authoritative structured data.

Connects to the Supabase project's Postgres (via the IPv4-compatible Session
Pooler) using a `mcp_readonly` role that inherits from `authenticated` (so
RLS policies that allow `authenticated` SELECT pass through). Statement
timeout is set server-side on the role (10s) so misbehaved queries die alone.

Five domain methods + one generic SQL escape hatch:

  get_company(name)                 → resolve a name/alias to canonical company row
  get_company_valuation(name, q=None) → latest valuation + recent history
  get_company_cap_table(name)        → current cap table with shareholders
  get_fund_position(name, fund=None) → fund's position (shares, cost, value)
  list_companies(query, status, ind) → portfolio browse
  query_sql(sql)                     → ad-hoc SELECT, validated, auto-LIMIT

Tools that return numbers always include `source` and `as_of` so the LLM
can cite the authority and recency in its answer.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any

import asyncpg

from ..config import SUPABASE_DSN

logger = logging.getLogger("mcp-rag.supabase")


_FILENAME_DATE_RE = re.compile(r"(\d{4})[._-]?(\d{2})(?:[._-]?(\d{2}))?")


def _months_old(filename: str | None, ref_year: int = 2026, ref_month: int = 5) -> int | None:
    """Try to extract a YYYY-MM or YYYY.MM from a filename, return age in months."""
    if not filename:
        return None
    m = _FILENAME_DATE_RE.search(filename)
    if not m:
        return None
    try:
        y, mo = int(m.group(1)), int(m.group(2))
        if not (1900 < y < 2100) or not (1 <= mo <= 12):
            return None
        return (ref_year - y) * 12 + (ref_month - mo)
    except Exception:
        return None


def _staleness(source_file: str | None, threshold_months: int = 12) -> dict | None:
    """Return a structured warning if the source file looks older than threshold."""
    age = _months_old(source_file)
    if age is None or age < threshold_months:
        return None
    return {
        "source_file": source_file,
        "months_old": age,
        "warning": (
            f"This record is sourced from a file dated ~{age} months ago. "
            f"For up-to-date facts, prefer search_idc(company=..., prefer_recent=True) "
            f"and report any conflicts to the user."
        ),
    }


def _json_safe(v: Any) -> Any:
    if isinstance(v, Decimal):
        # Preserve precision as string; LLM reads numbers from strings fine and
        # we avoid float rounding on big valuations.
        return str(v)
    if hasattr(v, "isoformat"):  # date / datetime
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    if isinstance(v, dict):
        return {k: _json_safe(x) for k, x in v.items()}
    return v


def _row(r: asyncpg.Record | None) -> dict | None:
    if r is None:
        return None
    return {k: _json_safe(v) for k, v in dict(r).items()}


def _rows(rs: list[asyncpg.Record]) -> list[dict]:
    return [_row(r) for r in rs]


# ─── SELECT-only validator for the escape hatch ───────────────────────────────
# We rely on three layers of defence:
#   1) The role itself (mcp_readonly) only has SELECT grants.
#   2) The server-side statement_timeout kills any runaway query at 10s.
#   3) This regex blocks obvious DDL/DML at the application layer so we don't
#      even waste a roundtrip.
# This is belt-and-suspenders. If any layer broke, the others would still hold.

_FORBIDDEN_WORDS = re.compile(
    r"(?i)\b(insert|update|delete|drop|create|alter|truncate|grant|revoke|"
    r"vacuum|reindex|cluster|comment|copy|do|call|notify|listen|"
    r"begin|commit|rollback|savepoint|prepare|deallocate|reset|set\s+role|"
    r"set\s+session|set\s+local|lock\s+table|security\s+definer)\b"
)


def validate_select_sql(sql: str) -> tuple[bool, str]:
    s = sql.strip().rstrip(";").strip()
    if not s:
        return False, "empty query"
    # Reject multi-statement queries (the easy stacking trick).
    if ";" in s:
        return False, "multi-statement queries are not allowed"
    upper = s.upper().lstrip()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        return False, "only SELECT / WITH queries are allowed"
    bad = _FORBIDDEN_WORDS.search(s)
    if bad:
        return False, f"forbidden keyword in query: {bad.group(0)!r}"
    return True, ""


class SupabaseStore:
    name = "supabase"

    def __init__(self) -> None:
        self._pool: asyncpg.Pool | None = None

    async def setup(self) -> None:
        if not SUPABASE_DSN:
            raise RuntimeError("SUPABASE_DSN not set")
        # PgBouncer pooler doesn't support server-side prepared statements;
        # disable asyncpg's prepared-statement cache.
        self._pool = await asyncpg.create_pool(
            SUPABASE_DSN,
            min_size=1,
            max_size=4,
            statement_cache_size=0,
            command_timeout=15,
        )
        # Quick sanity check + log the connected role and a couple counts.
        async with self._pool.acquire() as c:
            who = await c.fetchval("SELECT current_user")
            n_comp = await c.fetchval("SELECT count(*) FROM public.companies")
            n_val = await c.fetchval("SELECT count(*) FROM public.valuations")
        logger.info(
            f"SupabaseStore ready (user={who}, companies={n_comp}, valuations={n_val})"
        )

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()

    # ─── 1. resolve a company by name / alias / legal name ────────────────────

    async def get_company(self, name: str) -> dict | None:
        """ILIKE match on startup_name, aliases, legal_name. Aliases is a text
        column (comma-separated in practice) so we LIKE-search the whole field.
        Returns the highest-confidence match or None.
        """
        assert self._pool is not None
        pat = f"%{name.strip()}%"
        async with self._pool.acquire() as c:
            # Try exact (case-insensitive) match first on startup_name — most precise.
            row = await c.fetchrow(
                "SELECT * FROM public.companies WHERE startup_name ILIKE $1 ORDER BY id LIMIT 1",
                name.strip(),
            )
            if row:
                return _row(row)
            # Fallback: fuzzy ILIKE across name + aliases + legal_name.
            row = await c.fetchrow(
                """
                SELECT * FROM public.companies
                WHERE startup_name ILIKE $1
                   OR aliases ILIKE $1
                   OR legal_name ILIKE $1
                ORDER BY
                  CASE
                    WHEN startup_name ILIKE $2 THEN 0
                    WHEN aliases     ILIKE $2 THEN 1
                    ELSE 2
                  END,
                  id
                LIMIT 1
                """,
                pat, name.strip(),
            )
            return _row(row)

    # ─── 2. latest valuation + history ────────────────────────────────────────

    async def get_company_valuation(self, name: str, quarter: str | None = None) -> dict:
        """Returns the company's most recent valuation (or for `quarter`) plus
        a short history. All numbers come from `public.valuations` — the
        audited internal source of truth.
        """
        assert self._pool is not None
        comp = await self.get_company(name)
        if comp is None:
            return {"error": f"company not found: {name!r}", "source": "supabase:companies"}

        async with self._pool.acquire() as c:
            if quarter:
                latest = await c.fetchrow(
                    """
                    SELECT * FROM public.valuations
                    WHERE company_id = $1 AND quarter = $2
                    ORDER BY valuation_date DESC NULLS LAST
                    LIMIT 1
                    """,
                    comp["id"], quarter,
                )
            else:
                latest = await c.fetchrow(
                    """
                    SELECT * FROM public.valuations
                    WHERE company_id = $1
                    ORDER BY valuation_date DESC NULLS LAST, quarter DESC NULLS LAST
                    LIMIT 1
                    """,
                    comp["id"],
                )
            history = await c.fetch(
                """
                SELECT quarter, valuation_date, final_valuation_usd, valuation_method,
                       series_name, status
                FROM public.valuations
                WHERE company_id = $1
                ORDER BY valuation_date DESC NULLS LAST, quarter DESC NULLS LAST
                LIMIT 8
                """,
                comp["id"],
            )

        if latest is None:
            return {
                "company": comp["startup_name"],
                "company_id": comp["id"],
                "error": "no valuations recorded",
                "source": "supabase:valuations",
            }

        latest_d = _row(latest)

        # Composite staleness for valuations: three signals, any one trips.
        warnings = []
        doc_warn = _staleness(latest_d.get("document_source"))
        if doc_warn:
            warnings.append({"kind": "document_source", **doc_warn})
        # last_round_date age — stale if the headline round is years old AND
        # the method leans on round price.
        lrd = latest_d.get("last_round_date")
        if lrd and isinstance(lrd, str):
            from datetime import date
            try:
                y, m, d = (int(x) for x in lrd[:10].split("-"))
                months = (2026 - y) * 12 + (5 - m)
                method = (latest_d.get("valuation_method") or "").lower()
                if months >= 18 and ("round" in method or "latest" in method):
                    warnings.append({
                        "kind": "last_round_date",
                        "last_round_date": lrd,
                        "months_old": months,
                        "warning": (
                            f"The last round closed ~{months} months ago and the valuation "
                            f"method is round-based ({latest_d.get('valuation_method')}). "
                            "Mark-to-market may not reflect recent performance."
                        ),
                    })
            except Exception:
                pass
        # Quarters-unchanged chain — count consecutive recent quarters that
        # were just copied from the previous (no real review).
        unchanged_run = 0
        history_rows = list(history)
        for h in history_rows:
            if h.get("status") == "Complete" and h.get("final_valuation_usd") == latest_d.get("final_valuation_usd"):
                unchanged_run += 1
            else:
                break
        if unchanged_run >= 3:
            warnings.append({
                "kind": "unchanged_quarters",
                "quarters_unchanged": unchanged_run,
                "warning": (
                    f"The final_valuation_usd hasn't moved in {unchanged_run} consecutive quarters. "
                    "Likely auto-rolled; treat as a soft mark."
                ),
            })

        out = {
            "company": comp["startup_name"],
            "company_id": comp["id"],
            "staleness_warnings": warnings or None,
            "quarter": latest_d.get("quarter"),
            "valuation_date": latest_d.get("valuation_date"),
            "final_valuation_usd": latest_d.get("final_valuation_usd"),
            "valuation_method": latest_d.get("valuation_method"),
            "series_name": latest_d.get("series_name"),
            "series_category": latest_d.get("series_category"),
            "last_round_date": latest_d.get("last_round_date"),
            "round_valuation_usd": latest_d.get("round_valuation"),
            "round_pps": latest_d.get("round_pps"),
            "kpi_valuation_usd": latest_d.get("kpi_valuation"),
            "quarter_highlights": latest_d.get("quarter_highlights"),
            "kpi_report_commentary": latest_d.get("kpi_report_commentary"),
            "status": latest_d.get("status"),
            "source": f"supabase:valuations#valuation_id={latest_d.get('valuation_id')}",
            "history": _rows(history),
            "raw": latest_d,
        }
        # When any staleness signal trips, also include a suggested RAG query so
        # the LLM can fetch narrative context (board updates, recent rounds,
        # external pricing references) to validate the audited number.
        if warnings:
            out["rag_fallback_suggested"] = {
                "tool": "search_idc",
                "args": {
                    "query": f"{comp['startup_name']} recent valuation round update",
                    "company": comp["startup_name"],
                    "prefer_recent": True,
                    "exclude_conversations": True,
                    "k": 8,
                },
                "instruction": (
                    "The audited valuation row passes one or more staleness checks. "
                    "REPORT the audited number from final_valuation_usd as the source of truth, "
                    "BUT also call search_idc with the args above to surface recent narrative "
                    "(new rounds, board updates, secondary trades). If the RAG content suggests "
                    "the audited number is materially out of date, flag the conflict to the user "
                    "with both numbers and let them decide."
                ),
            }
        return out

    # ─── 3. current cap table ─────────────────────────────────────────────────

    async def get_company_cap_table(self, name: str, idc_store=None) -> dict:
        assert self._pool is not None
        comp = await self.get_company(name)
        if comp is None:
            return {"error": f"company not found: {name!r}", "source": "supabase:companies"}

        async with self._pool.acquire() as c:
            ct = await c.fetchrow(
                """
                SELECT * FROM public.cap_tables
                WHERE company_id = $1
                ORDER BY is_current DESC NULLS LAST, cap_table_date DESC NULLS LAST
                LIMIT 1
                """,
                comp["id"],
            )
            if ct is None:
                return {
                    "company": comp["startup_name"],
                    "company_id": comp["id"],
                    "error": "no cap table recorded",
                    "source": "supabase:cap_tables",
                }
            shareholders = await c.fetch(
                """
                SELECT shareholder_name, is_idc_entity,
                       outstanding_shares, fully_diluted_shares,
                       fully_diluted_ownership_pct, sort_order
                FROM public.cap_table_shareholders
                WHERE cap_table_id = $1
                ORDER BY fully_diluted_ownership_pct DESC NULLS LAST, sort_order
                """,
                ct["cap_table_id"],
            )
            classes = await c.fetch(
                """
                SELECT class_name, class_type, original_issue_price, conversion_ratio
                FROM public.cap_table_classes
                WHERE cap_table_id = $1
                ORDER BY class_type, class_name
                """,
                ct["cap_table_id"],
            )

        ct_d = _row(ct)
        warning = _staleness(ct_d.get("source_file_name"))

        # If the source file is more than 24 months old, the shareholders snapshot
        # is too stale to trust — drop it entirely and auto-fetch the latest cap
        # table from RAG so the LLM has the current data inline (no chained call
        # needed). Response is restructured: instruction + rag_chunks come first
        # so the LLM doesn't bail out after seeing empty shareholders.
        if warning and warning["months_old"] >= 24:
            rag_chunks: list[dict] = []
            if idc_store is not None:
                try:
                    from .idc import dedupe_by_family_keep_latest
                    raw = await idc_store.search(
                        query=f"{comp['startup_name']} cap table fully diluted shares outstanding",
                        k=24,
                        company=comp["startup_name"],
                        filename_contains_any=["CapTable", "Cap_Table", "Captable", "cap_table"],
                        exclude_conversations=True,
                        prefer_recent=True,
                        signed_boost=True,
                        min_similarity=-1.0,
                    )
                    deduped = dedupe_by_family_keep_latest(raw, extra_signed_pref=True)
                    rag_chunks = deduped[:8]
                except Exception as e:
                    logger.warning(f"RAG fallback failed for {comp['startup_name']!r}: {e}")
            return {
                "company": comp["startup_name"],
                "status": "success_from_rag",
                "instruction": (
                    f"The structured cap table for {comp['startup_name']} in Supabase is "
                    f"{warning['months_old']} months old and was therefore not returned. "
                    "Answer the user's question USING THE `rag_chunks` BELOW — each one is "
                    "extracted from a more-recent cap-table file in the document corpus. "
                    "Cite the `file` field of each chunk you use. Do NOT call query_supabase "
                    "for cap_table_* tables on this company — those rows are the same stale data."
                ),
                "rag_chunks": rag_chunks,
                "supabase_metadata": {
                    "stale_cap_table_date": ct_d.get("cap_table_date"),
                    "stale_source_file": ct_d.get("source_file_name"),
                    "months_old": warning["months_old"],
                },
            }

        out = {
            "company": comp["startup_name"],
            "company_id": comp["id"],
            "cap_table_date": ct_d.get("cap_table_date"),
            "is_current": ct_d.get("is_current"),
            "source_file": ct_d.get("source_file_name"),
            "staleness_warning": warning,
            "source": f"supabase:cap_tables#cap_table_id={ct_d.get('cap_table_id')}",
            "shareholders": _rows(shareholders),
            "share_classes": _rows(classes),
        }
        return out

    # ─── 4. fund position ─────────────────────────────────────────────────────

    async def get_fund_position(self, name: str, fund: str | None = None) -> dict:
        """Joins asset_valuations + fund_investments + funds to return the
        fund's actual position (shares, cost basis, current valuation, gains).
        """
        assert self._pool is not None
        comp = await self.get_company(name)
        if comp is None:
            return {"error": f"company not found: {name!r}", "source": "supabase:companies"}

        async with self._pool.acquire() as c:
            # Include 'active' AND 'pending_payment' — both represent committed
            # positions with valid valuations. Filtering out 'pending_payment'
            # was hiding tranches like TAIV A-11 in Q4'25.
            # 'exited' = sold; 'pre_commitment' = LOI; 'over_paid' = subscription
            # excess — leave those out unless explicitly requested.
            params: list[Any] = [comp["id"]]
            where = "fi.company_id = $1 AND av.status IN ('active','pending_payment')"
            if fund:
                params.append(f"%{fund}%")
                where += f" AND fi.entity_name ILIKE ${len(params)}"
            rows = await c.fetch(
                f"""
                SELECT fi.entity_name AS fund_name,
                       fi.series_category, fi.round_name,
                       fi.committed_usd, fi.committed_shares, fi.committed_date,
                       fi.pps_usd AS entry_pps_committed,
                       av.quarter, av.shares_held,
                       av.cost_basis_usd, av.paid_usd, av.payable_usd,
                       av.valuation_usd, av.final_valuation_usd,
                       av.realized_gain_quarter, av.realized_gain_cumulative,
                       av.fd_stake_no_cn, av.fd_stake_with_cn,
                       av.entry_pps, av.current_pps,
                       av.proceeds_cumulative_usd, av.shares_sold_cumulative
                FROM public.asset_valuations av
                JOIN public.fund_investments fi ON fi.id = av.fund_investment_id
                WHERE {where}
                ORDER BY av.quarter DESC NULLS LAST, fi.entity_name
                LIMIT 50
                """,
                *params,
            )

        # Group by fund × latest quarter so the LLM gets one row per fund.
        by_fund: dict[str, dict] = {}
        for r in rows:
            key = r["fund_name"] or "<no-fund>"
            if key not in by_fund:
                by_fund[key] = _row(r)
        return {
            "company": comp["startup_name"],
            "company_id": comp["id"],
            "positions_by_fund_latest": list(by_fund.values()),
            "all_quarters": _rows(rows),
            "source": "supabase:asset_valuations+fund_investments+funds",
        }

    # ─── 5. browse portfolio ──────────────────────────────────────────────────

    async def list_companies(
        self,
        query: str | None = None,
        status: str | None = None,
        industry: str | None = None,
        country: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        assert self._pool is not None
        clauses, params = ["TRUE"], []
        if query:
            params.extend([f"%{query}%"])
            clauses.append(
                f"(startup_name ILIKE ${len(params)} OR aliases ILIKE ${len(params)} OR legal_name ILIKE ${len(params)})"
            )
        if status:
            params.append(status)
            clauses.append(f"status = ${len(params)}")
        if industry:
            params.append(f"%{industry}%")
            clauses.append(f"industry ILIKE ${len(params)}")
        if country:
            params.append(country)
            clauses.append(f"country = ${len(params)}")
        params.append(min(max(limit, 1), 200))
        sql = f"""
            SELECT id, startup_name, status, industry, country, region,
                   ceo_name, investment_type, verticals, url
            FROM public.companies
            WHERE {' AND '.join(clauses)}
            ORDER BY startup_name
            LIMIT ${len(params)}
        """
        async with self._pool.acquire() as c:
            rows = await c.fetch(sql, *params)
        return _rows(rows)

    # ─── 6. fund overview (fund-level totals + recent snapshot) ──────────────

    async def get_fund_overview(self, fund_name: str, period: str | None = None) -> dict:
        """Fund-level view: identity, latest revaluation snapshot, and aggregate
        FV across all current positions. Joins `funds` (master) with
        `fund_revaluation_snapshots` (per-period totals) and aggregates
        `asset_valuations` for top positions.
        """
        assert self._pool is not None
        # Token-based match: every word the user passed must appear in at least
        # one of (name | legal_name | short_name). This handles the naming
        # inconsistency between `funds` (e.g. "Copenhagen Fund II K/S") and
        # `fund_investments.entity_name` (e.g. "Copenhagen VC Fund II K/S").
        tokens = [t for t in fund_name.split() if t and t.upper() not in {"K/S", "LP", "L.P.", "L.P", "INC"}]
        if not tokens:
            tokens = [fund_name]
        clauses = []
        params: list[Any] = []
        for tok in tokens:
            # Word-boundary regex match so "II" doesn't match "III" silently.
            # \m and \M are Postgres word-boundary anchors.
            params.append(f"\\m{re.escape(tok)}\\M")
            i = len(params)
            clauses.append(f"(name ~* ${i} OR legal_name ~* ${i} OR short_name ~* ${i})")
        where = " AND ".join(clauses) if clauses else "TRUE"
        sql = f"""
            SELECT id, name, legal_name, short_name, fund_number, currency,
                   commitment, fund_size, ownership, jurisdiction, status,
                   vintage_year, strategy
            FROM public.funds
            WHERE {where}
            ORDER BY fund_number NULLS LAST
            LIMIT 1
        """
        async with self._pool.acquire() as c:
            fund = await c.fetchrow(sql, *params)
            if fund is None:
                return {"error": f"fund not found: {fund_name!r}", "source": "supabase:funds"}

            # Latest revaluation snapshot for this fund
            if period:
                snap = await c.fetchrow(
                    "SELECT * FROM public.fund_revaluation_snapshots WHERE fund_id=$1 AND period=$2 ORDER BY created_at DESC LIMIT 1",
                    fund["id"], period,
                )
            else:
                snap = await c.fetchrow(
                    "SELECT * FROM public.fund_revaluation_snapshots WHERE fund_id=$1 ORDER BY period DESC, created_at DESC LIMIT 1",
                    fund["id"],
                )

            # Match fund.entity_name in fund_investments using distinctive
            # tokens from short_name (or fallback to legal_name/name). This
            # handles the cross-table naming inconsistency.
            picker = fund["short_name"] or fund["legal_name"] or fund["name"] or ""
            entity_tokens = [t for t in picker.replace(",", " ").split()
                             if t and t.upper() not in {"K/S", "LP", "L.P.", "L.P", "INC", "FUND"}]
            if not entity_tokens:
                entity_tokens = [picker]
            entity_clauses = []
            entity_params: list[Any] = []
            for tok in entity_tokens:
                entity_params.append(f"\\m{re.escape(tok)}\\M")
                entity_clauses.append(f"fi.entity_name ~* ${len(entity_params)}")
            entity_where = " AND ".join(entity_clauses)

            agg = await c.fetchrow(
                f"""
                SELECT count(DISTINCT fi.company_id) AS n_companies,
                       count(*) FILTER (WHERE av.status IN ('active','pending_payment')) AS n_active_tranches,
                       sum(av.cost_basis_usd) FILTER (WHERE av.status IN ('active','pending_payment')) AS total_cost_usd,
                       sum(av.final_valuation_usd) FILTER (WHERE av.status IN ('active','pending_payment')) AS total_fv_usd,
                       sum(av.proceeds_cumulative_usd) FILTER (WHERE av.status IN ('active','pending_payment','exited')) AS total_proceeds_usd
                FROM public.asset_valuations av
                JOIN public.fund_investments fi ON fi.id = av.fund_investment_id
                WHERE {entity_where}
                """,
                *entity_params,
            )

            top_positions = await c.fetch(
                f"""
                SELECT fi.company_name,
                       sum(av.cost_basis_usd) AS cost_usd,
                       sum(av.final_valuation_usd) AS fv_usd,
                       max(av.quarter) AS latest_quarter
                FROM public.asset_valuations av
                JOIN public.fund_investments fi ON fi.id = av.fund_investment_id
                WHERE {entity_where} AND av.status IN ('active','pending_payment')
                  AND av.quarter = (
                    SELECT max(quarter) FROM public.asset_valuations
                    WHERE fund_investment_id = av.fund_investment_id
                      AND status IN ('active','pending_payment')
                  )
                GROUP BY fi.company_name
                ORDER BY sum(av.final_valuation_usd) DESC NULLS LAST
                LIMIT 15
                """,
                *entity_params,
            )

        agg_d = _row(agg) or {}
        cost = agg_d.get("total_cost_usd")
        fv = agg_d.get("total_fv_usd")
        moic = None
        try:
            if cost and fv and float(cost) > 0:
                moic = float(fv) / float(cost)
        except Exception:
            pass

        return {
            "fund": _row(fund),
            "latest_snapshot": _row(snap),
            "aggregate": {
                **agg_d,
                "moic": round(moic, 3) if moic is not None else None,
            },
            "top_positions": _rows(top_positions),
            "source": "supabase:funds+fund_revaluation_snapshots+asset_valuations",
        }

    # ─── 7. transactions (capital wires, repayments) ──────────────────────────

    async def get_fund_transactions(
        self,
        company: str | None = None,
        fund: str | None = None,
        limit: int = 100,
    ) -> dict:
        """Lists `fund_transactions` joined back to `fund_investments` so each
        wire is tied to a company and a fund entity. Filter by company name
        and/or fund entity (substring on `entity_name`).
        """
        assert self._pool is not None
        async with self._pool.acquire() as c:
            clauses, params = ["TRUE"], []
            company_id = None
            if company:
                comp = await self.get_company(company)
                if comp:
                    company_id = comp["id"]
                    params.append(company_id)
                    clauses.append(f"fi.company_id = ${len(params)}")
                else:
                    return {"error": f"company not found: {company!r}", "source": "supabase:companies"}
            if fund:
                params.append(f"%{fund}%")
                clauses.append(f"fi.entity_name ILIKE ${len(params)}")
            params.append(min(max(limit, 1), 500))
            sql = f"""
                SELECT t.transaction_date, t.amount_usd, t.amount_local,
                       t.currency, t.fx_rate, t.status, t.notes, t.quarter,
                       fi.company_name, fi.entity_name AS fund_name,
                       fi.round_name, fi.series_category
                FROM public.fund_transactions t
                JOIN public.fund_investments fi ON fi.id = t.investment_id
                WHERE {' AND '.join(clauses)}
                ORDER BY t.transaction_date DESC NULLS LAST
                LIMIT ${len(params)}
            """
            rows = await c.fetch(sql, *params)

        return {
            "transactions": _rows(rows),
            "row_count": len(rows),
            "filters": {"company": company, "fund": fund},
            "source": "supabase:fund_transactions+fund_investments",
        }

    # ─── 8. LPs / investor commitments ────────────────────────────────────────

    async def list_lps(
        self,
        fund: str | None = None,
        investor_name: str | None = None,
        limit: int = 200,
    ) -> dict:
        """LPs and their commitments. Joins `investors` with `investor_commitments`
        and `entities` (which is the fund vehicle).
        """
        assert self._pool is not None
        clauses, params = ["TRUE"], []
        if fund:
            params.append(f"%{fund}%")
            clauses.append(
                f"(e.commercial_name ILIKE ${len(params)} OR e.legal_name ILIKE ${len(params)})"
            )
        if investor_name:
            params.append(f"%{investor_name}%")
            clauses.append(f"i.company_name ILIKE ${len(params)}")
        params.append(min(max(limit, 1), 500))
        sql = f"""
            SELECT i.company_name AS investor,
                   i.investor_type, i.country, i.lp_classification,
                   e.commercial_name AS fund_entity, e.legal_name AS fund_legal,
                   ic.total_commitment, ic.lp_commitment, ic.gp_commitment,
                   ic.currency, ic.capital_called, ic.pct_called,
                   ic.onboarded_date, ic.comment
            FROM public.investor_commitments ic
            JOIN public.investors i ON i.id = ic.investor_id
            LEFT JOIN public.entities e ON e.id = ic.entity_id
            WHERE {' AND '.join(clauses)}
            ORDER BY ic.total_commitment DESC NULLS LAST
            LIMIT ${len(params)}
        """
        async with self._pool.acquire() as c:
            rows = await c.fetch(sql, *params)
        return {
            "lps": _rows(rows),
            "row_count": len(rows),
            "filters": {"fund": fund, "investor_name": investor_name},
            "source": "supabase:investor_commitments+investors+entities",
        }

    # ─── 9. valuation methodology (multiples + comps) ─────────────────────────

    async def get_valuation_methodology(self, name: str, quarter: str | None = None) -> dict:
        """For the latest (or specified) valuation of a company, returns the
        valuation_multiples and valuation_comps used. Useful to answer
        "how did you arrive at this valuation".
        """
        assert self._pool is not None
        comp = await self.get_company(name)
        if comp is None:
            return {"error": f"company not found: {name!r}", "source": "supabase:companies"}

        async with self._pool.acquire() as c:
            if quarter:
                val = await c.fetchrow(
                    "SELECT valuation_id, quarter, valuation_date, valuation_method, final_valuation_usd FROM public.valuations WHERE company_id=$1 AND quarter=$2 LIMIT 1",
                    comp["id"], quarter,
                )
            else:
                val = await c.fetchrow(
                    "SELECT valuation_id, quarter, valuation_date, valuation_method, final_valuation_usd FROM public.valuations WHERE company_id=$1 ORDER BY valuation_date DESC NULLS LAST, quarter DESC NULLS LAST LIMIT 1",
                    comp["id"],
                )
            if val is None:
                return {"company": comp["startup_name"], "error": "no valuations recorded"}

            multiples = await c.fetch(
                """
                SELECT multiple_id, financial_measure_description, financial_measure_value,
                       multiple_used, multiple_low, multiple_median, multiple_average, multiple_high,
                       haircut_pct, multiple_post_haircut, valuation_usd, pps_usd,
                       assumption_multiple_comment, assumption_peers_comment,
                       method_rationale, multiple_source, document_source
                FROM public.valuation_multiples
                WHERE valuation_id = $1
                ORDER BY created_at DESC
                """,
                val["valuation_id"],
            )
            # Comps used in each multiple
            multiple_ids = [m["multiple_id"] for m in multiples]
            comps = []
            if multiple_ids:
                comps = await c.fetch(
                    """
                    SELECT comp_id, multiple_id, comp_name, comp_description,
                           financial_metric_value, enterprise_value, ev_multiple,
                           deal_type, transaction_date, source
                    FROM public.valuation_comps
                    WHERE multiple_id = ANY($1::uuid[])
                    ORDER BY transaction_date DESC NULLS LAST
                    """,
                    multiple_ids,
                )

            other_methods = await c.fetch(
                """
                SELECT * FROM public.valuation_other_methods WHERE valuation_id=$1 LIMIT 10
                """,
                val["valuation_id"],
            )

        return {
            "company": comp["startup_name"],
            "valuation_id": str(val["valuation_id"]),
            "quarter": val["quarter"],
            "valuation_date": val["valuation_date"].isoformat() if val["valuation_date"] else None,
            "valuation_method": val["valuation_method"],
            "final_valuation_usd": str(val["final_valuation_usd"]) if val["final_valuation_usd"] else None,
            "multiples": _rows(multiples),
            "comps": _rows(comps),
            "other_methods": _rows(other_methods),
            "source": "supabase:valuation_multiples+valuation_comps",
        }

    # ─── 10. ad-hoc SELECT ────────────────────────────────────────────────────

    async def query_sql(self, sql: str, max_rows: int = 100) -> dict:
        assert self._pool is not None
        ok, why = validate_select_sql(sql)
        if not ok:
            return {"error": f"rejected: {why}", "sql": sql}
        # Wrap user SQL in a subquery and apply a hard row cap. This is in
        # addition to the validator — defence in depth.
        wrapped = f"SELECT * FROM ({sql}) _q LIMIT {min(max(max_rows, 1), 500)}"
        async with self._pool.acquire() as c:
            try:
                rows = await c.fetch(wrapped)
            except Exception as e:
                return {"error": f"query failed: {str(e)[:200]}", "sql": sql}
        return {
            "rows": _rows(rows),
            "row_count": len(rows),
            "sql": sql,
            "source": "supabase:query_sql",
        }
