# A.brain MCP — Tools Reference

Last updated: 2026-05-18

This MCP exposes 12 tools that let an LLM query Santos's IDC Ventures
knowledge base. Two data sources, one shared interface.

---

## 1. Architecture at a glance

```
              ┌────────────────────────────────────────────────────┐
              │   Claude app (mobile/web/desktop/code)             │
              │   ────────────────────────────────────────────     │
              │   sends queries via MCP protocol over HTTPS        │
              └─────────────────┬──────────────────────────────────┘
                                │ Authorization: Bearer <JWT>
                                ▼
              ┌────────────────────────────────────────────────────┐
              │   mcp-rag  (Docker, port 8650, OAuth 2.1 + PKCE)   │
              │                                                    │
              │   12 tools  ─►  routes to one of 4 stores          │
              └──┬──────────────┬──────────────┬───────────────┬──┘
                 │              │              │               │
        ┌────────▼───┐    ┌─────▼─────┐  ┌────▼──────┐  ┌────▼──────┐
        │ Supabase   │    │ Chroma    │  │ pgvector  │  │ pgvector  │
        │ Postgres   │    │ (IDC)     │  │ (legal)   │  │ (football)│
        │ AUTHORITY  │    │ docs+     │  │ UK case   │  │ sports    │
        │ (audited)  │    │ emails    │  │ ~50k      │  │ ~13k      │
        │ ~60 tables │    │ ~830k     │  │           │  │           │
        └────────────┘    └───────────┘  └───────────┘  └───────────┘
            ▲                  ▲              ▲              ▲
            │                  │              │              │
       9 SQL tools        search_idc     search_legal   search_football
```

## 2. Two-layer mental model

| Layer | Source | Use for |
|---|---|---|
| **Authority** | Supabase Postgres | Numbers, ownership, audited valuations, fund positions, cap tables, transactions, LP commitments |
| **Context** | Chroma + pgvector RAG | Narrative, signed legal docs, emails, board decks, memos, history, why-and-how |

**Rule of thumb**: on any factual conflict, **Supabase wins**. RAG content can be stale or partial. If Supabase data is flagged stale (older than 12-24 months), the tool returns a `staleness_warning` and a `rag_fallback_suggested` query for cross-checking.

---

## 3. The 12 tools

### Group A — Unstructured search (3 tools)

These embed the query with the appropriate model and do cosine search.

#### `search_idc(query, k=6, ...)`

**Purpose**: Search the IDC Ventures portfolio corpus (~830k chunks across 40+ companies — SharePoint docs, emails, decks, memos, financials, legal).

**When to use**:
- Need narrative context (deal history, board discussion, why something changed)
- Looking for a signed legal document (SHA, CLA, SPA, Term Sheet, Articles)
- Email threads about a topic
- Metric history / KPI evolution
- Cross-document synthesis

**All filters**:
| Param | Type | Default | Purpose |
|---|---|---|---|
| `query` | str | — | Natural-language query. Embeds with text-embedding-3-large (3072d). |
| `k` | int | 6 | Top-k results. |
| `min_similarity` | float | 0.05 | Cosine threshold. Use `-1` when filtering by filename (no semantic floor needed). |
| `company` | str \| None | None | Exact-match metadata company (case-sensitive). E.g. `"Coru"`, `"CookUnity"`. |
| `category` | str \| None | None | Single category. E.g. `"Legal"`. |
| `category_in` | list[str] \| None | None | Multiple categories OR-matched. |
| `filename_contains` | str \| None | None | Substring of filename (case-insensitive). |
| `filename_contains_any` | list[str] \| None | None | List of substrings OR-matched. |
| `exclude_conversations` | bool | False | Skip email thread chunks (only documents). |
| `only_conversations` | bool | False | Only email thread chunks. Mutually exclusive with above. |
| `prefer_recent` | bool | False | Boost newer dates (caps at +0.15). |
| `signed_boost` | bool | False | Boost SIGNED/EXECUTED/FINAL above DRAFT. |
| `dedupe_versions` | bool | False | Collapse near-duplicate versions of the same document family. |

**Categories available** (per company; varies):
`Board & Governance` · `Legal` · `Capital Raise` · `Financial Reporting` · `Operations` · `Investor Relations` · `Deal & M&A` · `HR & Team` · `Conversations` · `_conversations`

**Common recipes** (most-used patterns):

```python
# Latest signed SHA / CLA / SPA / Term Sheet (auto-dedupe versions)
search_idc(
    query="SHA signed executed",
    company="Coru",
    category_in=["Legal", "Capital Raise", "Board & Governance"],
    filename_contains_any=["SHA", "Shareholders"],
    exclude_conversations=True,
    signed_boost=True,
    prefer_recent=True,
    dedupe_versions=True,
    min_similarity=-1,
)

# Articles of Association / Estatutos (current)
search_idc(
    query="articles of association estatutos",
    company="Coru",
    category_in=["Legal", "Board & Governance"],
    filename_contains_any=["AoA", "Estatutos", "Bylaws", "Articles"],
    exclude_conversations=True,
    signed_boost=True,
    prefer_recent=True,
    dedupe_versions=True,
    min_similarity=-1,
)

# Email threads about a topic
search_idc(
    query="valuation discussion",
    company="Coru",
    only_conversations=True,
    prefer_recent=True,
    min_similarity=-1,
)

# Metric history (sort the returned hits by date asc afterwards)
search_idc(
    query="ARR revenue quarterly",
    company="Bankingly",
    category_in=["Financial Reporting", "Operations", "Investor Relations"],
    filename_contains_any=["ARR", "Revenue", "KPI", "Financial"],
    exclude_conversations=True,
    min_similarity=-1,
)
```

**Returns**: list of chunks, each with `source`, `title`, `file`, `company`, `category`, `date`, `is_conversation`, `content`, `similarity`. Empty list = no relevant content; **don't fabricate**.

---

#### `search_legal(query, k=6, ...)`

**Purpose**: Search the UK legal case corpus (~50k chunks: pleadings, witness statements, contracts, court filings, emails).

**When to use**: any question about the UK case. Ask in **English** — the corpus and the embedding model (MiniLM 384d) are English-biased.

**Params**:
| Param | Type | Purpose |
|---|---|---|
| `query` | str | Natural-language. Embedded with MiniLM-L6-v2 (UK case) + OpenAI 3-small (inbox). |
| `k` | int | Top-k (default 6). |
| `doc_type` | str \| None | One of: `email`, `contract`, `financial`, `letter`, `court_claim`, `board_communication`, `legal_advice`, `witness_statement`, `evidence`, `court_application`, `court_order`, `other`. |
| `party` | str \| None | One of: `us`, `solicitor`, `opponent`, `court`, `other`. |
| `after_date` | str \| None | ISO `YYYY-MM-DD`. |
| `before_date` | str \| None | ISO `YYYY-MM-DD`. |
| `prefer_recent` | bool | Boost newer dates. |

**Example**: "what did our witness statement say about strike-out"
```python
search_legal(
    query="strike-out application",
    doc_type="witness_statement",
    party="us",
    prefer_recent=True,
)
```

**Returns**: chunks merged from `themis.chunks` (UK case) and `themis.chunks_inbox` (RAG email inbox), each with `source`, `title`, `file`, `doc_type`, `party`, `date`, `content`, `similarity`.

---

#### `search_football(query, k=6, min_similarity=0.05)`

**Purpose**: Search the football / sports business research corpus.

**When to use**: anything sports / football related (decks, KPIs, deal memos).

**Returns**: chunks merged from `santos_v5.sports_chunks` and `santos_v5.football_inbox_chunks`.

---

### Group B — Supabase: company-level (4 tools)

These are the **authoritative** sources for facts about portfolio companies.

#### `get_company(name)`

**Purpose**: Resolve a free-form name (or alias) to the canonical company record.

**When to use**: BEFORE calling any other Supabase tool, if you're unsure about exact name. Most other tools also do internal name resolution, so explicit calls are rare.

**Params**: `name: str` — matches case-insensitive against `startup_name`, `aliases`, `legal_name`.

**Returns**: a single company row from `public.companies` or `null`. Fields include `id`, `startup_name`, `aliases`, `legal_name`, `status`, `industry`, `country`, `governance`, `ceo_name`, `cfo_name`, `verticals`, `url`, `investment_type`, `created_at`.

---

#### `get_company_valuation(name, quarter=None, include_methodology=False)`

**Purpose**: AUTHORITATIVE quarterly valuation (= what IDC officially marks the company at).

**When to use**: ANY question about a company's valuation, last round, headline number.

**Params**:
| Param | Type | Purpose |
|---|---|---|
| `name` | str | Company name. |
| `quarter` | str \| None | E.g. `"2025-Q4"`. Default: latest. |
| `include_methodology` | bool | When True, also returns `methodology` with `multiples`, `comps`, `other_methods` used (formerly the separate `get_valuation_methodology` tool). |

**Returns**:
```python
{
  "company": "Osigu",
  "quarter": "2026-Q1",
  "valuation_date": "2026-03-31",
  "final_valuation_usd": "81261524",        # USD, string for precision
  "valuation_method": "Latest Round",       # or "Multiple", "DCF", etc.
  "series_name": "Series C",
  "last_round_date": "2025-10-06",
  "round_valuation_usd": ...,
  "kpi_valuation_usd": ...,
  "quarter_highlights": "...",
  "status": "Complete",
  "source": "supabase:valuations#...",
  "history": [...],                          # last 8 quarters
  "staleness_warnings": [...] | None,        # see below
  "rag_fallback_suggested": {...} | None,    # if stale
  "methodology": {...},                       # if include_methodology=True
}
```

**Staleness warnings** — any of these trip:
- `document_source` file is >12 months old
- `last_round_date` is >18 months old AND method is round-based
- `final_valuation_usd` hasn't moved in 3+ consecutive quarters (auto-rolled)

When staleness is non-empty: report the audited number AS PRIMARY ANSWER but call the `rag_fallback_suggested.tool` in parallel. **Flag conflicts to the user — don't pick one silently.**

---

#### `get_company_cap_table(name)`

**Purpose**: AUTHORITATIVE current cap table for a portfolio company.

**Returns**:
```python
{
  "company": "RecargaPay",
  "cap_table_date": "2026-01-01",
  "is_current": True,
  "source_file": "RecargaPay Holdings Inc. ... Cap Table.xlsx",
  "shareholders": [
    {
      "shareholder_name": "Rodrigo Teijeiro",
      "is_idc_entity": False,
      "outstanding_shares": "1234567",
      "fully_diluted_shares": "1234567",
      "fully_diluted_ownership_pct": "14.96",
    },
    ...
  ],
  "share_classes": [...],
  "staleness_warning": {...} | None,
}
```

**Special behavior — stale cap table**:
If the source_file is **>24 months old**, the tool **strips the `shareholders` and `share_classes` arrays** (returns empty lists) and sets:
- `rag_fallback_required: true`
- `suggested_rag_query: {...}` — exact `search_idc` call to run next

The LLM is instructed to **NOT cite numbers from the empty arrays** and instead use the RAG fallback to find the latest cap table from indexed XLSX/PDF files.

---

#### `get_fund_position(name, fund=None)`

**Purpose**: AUTHORITATIVE fund-level position in a portfolio company — shares held, cost basis paid, current valuation, realized gains.

**Params**:
- `name: str` — portfolio company
- `fund: str | None` — substring filter on fund entity name (e.g. `"Fund II"`, `"Copenhagen"`)

**Returns**:
```python
{
  "company": "TAIV",
  "positions_by_fund_latest": [   # one row per fund (the latest quarter)
    {
      "fund_name": "Copenhagen VC Fund II K/S",
      "quarter": "2026-Q1",
      "shares_held": "2139107",
      "cost_basis_usd": "6250000",
      "paid_usd": "6250000",
      "final_valuation_usd": "9093165",
      "realized_gain_cumulative": "0",
      "entry_pps": "2.429",
      "current_pps": "4.2509",
      "fd_stake_no_cn": "0.0874",
      ...
    }
  ],
  "all_quarters": [...],   # full timeline
}
```

Joins `asset_valuations` × `fund_investments`. Includes `status IN ('active','pending_payment')` (excludes `exited`, `pre_commitment`, `over_paid`).

---

### Group C — Supabase: fund + LP level (4 tools)

#### `list_companies(query=None, status=None, industry=None, country=None, limit=50)`

**Purpose**: Browse the portfolio. Returns compact rows for many companies.

**Params**:
- `query` — substring of name/alias/legal_name
- `status` — `"Active"`, `"Realized"`, `"Written-off"`
- `industry` — substring (e.g. `"fintech"`)
- `country` — ISO 2-letter (`"AR"`, `"MX"`, `"BR"`)
- `limit` — 1..200

**Returns**: list of `{id, startup_name, status, industry, country, region, ceo_name, investment_type, verticals, url}`.

---

#### `get_fund_overview(fund_name, period=None)`

**Purpose**: Fund-level identity + aggregate metrics across all positions.

**Params**:
- `fund_name` — token-matched against `funds.name / legal_name / short_name`. E.g. `"IDC Ventures II"`, `"Copenhagen Fund II"`, `"K50 III"`.
- `period` — `"2026-Q1"` for a specific quarter snapshot.

**Returns**:
```python
{
  "fund": { "id", "name", "legal_name", "fund_number", "vintage_year",
            "commitment", "fund_size", "currency", "jurisdiction", "strategy" },
  "latest_snapshot": {              # from fund_revaluation_snapshots
    "period", "closing_book_value_usd", "revaluation_multiple",
    "wired_to_date_usd", "pending_usd", "total_distributions_usd", ...
  },
  "aggregate": {                    # computed from asset_valuations
    "n_companies", "n_active_tranches",
    "total_cost_usd", "total_fv_usd", "total_proceeds_usd", "moic",
  },
  "top_positions": [...],           # top 15 companies by FV
}
```

Real-world MOICs (May 2026): IDC Ventures I = 2.10x, IDC Ventures II = 1.31x.

---

#### `get_fund_transactions(company=None, fund=None, limit=100)`

**Purpose**: Actual capital movements (wires, capital calls, repayments). AUTHORITATIVE — money that moved.

**Params**:
- `company` — filter by company name
- `fund` — substring of fund entity name
- `limit` — 1..500

**Returns**: list of `{transaction_date, amount_usd, amount_local, currency, fx_rate, status, notes, quarter, company_name, fund_name, round_name, series_category}` ordered by date DESC.

---

#### `list_lps(fund=None, investor_name=None, limit=200)`

**Purpose**: Limited Partners and their commitments per fund vehicle.

**Returns**: list of `{investor, investor_type, country, lp_classification, fund_entity, fund_legal, total_commitment, lp_commitment, gp_commitment, currency, capital_called, pct_called, onboarded_date, comment}` ordered by commitment DESC.

---

### Group D — Escape hatch (1 tool)

#### `query_supabase(sql, max_rows=100)`

**Purpose**: Ad-hoc SQL when none of the specialized tools fit. Use sparingly — specialized tools are pre-shaped and have safety logic (staleness warnings, etc.).

**Safety rails**:
- SELECT / WITH only — rejects INSERT, UPDATE, DELETE, DDL
- Single-statement only (no `;`-chains)
- Auto-wrapped with `LIMIT max_rows` (cap 500)
- Server-side `statement_timeout = 10s` on the `mcp_readonly` role
- Every query logged to `usage.jsonl`

**Schema overview** (key tables):

```
companies                  62   — master list
valuations                 944  — quarterly company valuations
asset_valuations           3654 — per-tranche fund positions
cap_tables                 63   — cap table snapshots (header)
cap_table_shareholders     3840 — shareholders × snapshot
cap_table_holdings         6584 — class-level holdings
cap_table_classes          491  — share class details
company_financial_lines    22198 — line items
company_financial_periods  501
funds                      14   — IDC + co-invest funds
fund_investments           329  — investment records
fund_transactions          822  — wires / calls
fund_revaluation_snapshots 25   — per-period fund totals
fund_valuations            45
investors                  570  — LPs
investor_commitments       914  — LP × fund commitment
valuation_multiples        51   — multiples per valuation
valuation_comps            193  — public/private comps
document_chunks            122k — Supabase-side RAG (parallel to Chroma)
```

**Example**:
```python
query_supabase("""
  SELECT c.startup_name, v.quarter, v.final_valuation_usd, v.valuation_method
  FROM valuations v JOIN companies c ON c.id = v.company_id
  WHERE v.quarter = '2026-Q1' AND v.final_valuation_usd > 100000000
  ORDER BY v.final_valuation_usd DESC
""")
```

---

## 4. Decision tree (LLM orchestration)

```
User question
  │
  ├─► About a number / fact about a company?
  │     │
  │     ├─► Valuation              → get_company_valuation
  │     ├─► Cap table / ownership  → get_company_cap_table
  │     ├─► IDC's position / cost  → get_fund_position
  │     ├─► Methodology used       → get_company_valuation(include_methodology=True)
  │     └─► How was X valued       → get_company_valuation(include_methodology=True)
  │
  ├─► About a fund (not a company)?
  │     ├─► Fund identity + totals → get_fund_overview
  │     ├─► Capital wires          → get_fund_transactions
  │     └─► LPs / commitments      → list_lps
  │
  ├─► Browse portfolio?            → list_companies
  │
  ├─► Need a signed legal doc?     → search_idc
  │                                    (filename_contains_any + signed_boost
  │                                     + dedupe_versions + category_in=[Legal,...])
  │
  ├─► Email thread / discussion?   → search_idc(only_conversations=True)
  │
  ├─► Metric history / timeline?   → search_idc(category_in=[Financial..],
  │                                    filename_contains_any=[metric keywords])
  │
  ├─► UK legal case?               → search_legal
  ├─► Football / sports?           → search_football
  │
  └─► Need a query none of the above fits?  → query_supabase
```

### Tie-breakers

- **Numbers**: Supabase wins. Even if `search_idc` finds a memo saying "valuation is $X", `get_company_valuation` is the official answer. Cite both if they differ; flag conflict.
- **Staleness flagged**: If Supabase tool returns `staleness_warning`, run the suggested RAG query, compare. RAG wins if Supabase source is >24mo old.
- **0 hits in RAG**: don't fabricate. Tell the user "no documents found about X in the indexed corpus".

---

## 5. Auth / access

- OAuth 2.1 + PKCE, JWT-signed access tokens (90-day TTL)
- Identity layer: invitation tokens (Santos generates one per user via `scripts/make-invite`)
- Rate limits: 30 req/min, 1000/day per user, 10000/day global

To onboard a new user, see `README.md` (Setup section).

---

## 6. Known limitations

- **Embedding-model mismatch across corpora**: 
  - IDC Chroma: text-embedding-3-large (3072d)
  - Legal inbox: text-embedding-3-small (1536d)
  - UK case: MiniLM (384d) — English-only
  - Football: text-embedding-3-small + 3-large for sports_chunks
  - Single tool can't merge across them.

- **Two-naming-schema problem**: 
  - rag-ingest chunks (from `[RAG:IDC]` emails) have `email_id, source_kind, source_name, chunk_idx` metadata
  - rag_database chunks (from SharePoint/PST) have `company, filename, chunk_index, category` metadata
  - Cross-schema filters: pick which set with `only_conversations` / `exclude_conversations`.

- **Stale Supabase rows**: cap tables for ~half the companies still point to 2022 source files. The staleness/fallback logic compensates, but the right fix is to re-parse XLSX cap tables and update rows. Manual process for now.

- **`document_chunks` (122k chunks in Supabase)**: a parallel RAG store exists in Supabase. Not currently exposed as a separate tool — overlaps with `search_idc` (Chroma).

- **Name canonicalization**: same company can appear in metadata under different cases / spaces (e.g. `"Tienda Pago"` vs `"Tiendapago"`, `"Bob W"` vs `"BobW"`). Consult `get_company` for the canonical form.

---

## 7. Operational

- **Logs**:
  - Container: `docker logs mcp-rag --tail 50 -f`
  - Per-query usage: `~/core/mcp-rag/logs/usage.jsonl` (JSONL)
  - Analyze: `~/core/mcp-rag/scripts/usage [summary|tail|user X|tool X|today|csv]`

- **Health check**:
  ```bash
  curl -s https://mcp.psn365.fit/.well-known/oauth-authorization-server | python3 -m json.tool
  ```

- **Restart**: `cd ~/core/mcp-rag && docker compose restart mcp-rag`
- **Rebuild after code change**: `docker compose up -d --build`

- **Where the data lives**:
  - Chroma store: `/home/santos/idc.ventures/inbox/rag_db/chroma/` (mounted RO)
  - Source XLSX/PDFs: `/home/santos/idc.ventures/inbox/sharepoint/<COMPANY>/`
  - Archived zips: `/home/santos/idc.ventures/inbox/zips/`
  - Supabase: `aws-1-eu-west-1.pooler.supabase.com:5432/postgres` (read-only role `mcp_readonly`)
  - Legal pgvector: `stones-bonham-db:5432/themis`
  - Football pgvector: `stones-wood:5432/santos_v5`

---

## 8. Worked examples

### Example 1: "What's the latest Coru valuation and how was it calculated?"

```python
# Single call covers both
result = get_company_valuation(name="Coru", include_methodology=True)
# → final_valuation_usd: ~$50M, method "Multiple", series "Convertible Note"
# → methodology.multiples: [{financial_measure: "...", multiple_used: 2.06, ...}]
```

### Example 2: "Show me the signed SHA of CookUnity"

```python
result = search_idc(
    query="SHA shareholders agreement signed",
    company="CookUnity",
    category_in=["Legal","Capital Raise","Board & Governance"],
    filename_contains_any=["SHA", "Shareholders"],
    exclude_conversations=True,
    signed_boost=True,
    dedupe_versions=True,
    min_similarity=-1,
    k=5,
)
# → top result is the latest SIGNED file (FINAL/EXECUTED prioritized)
```

### Example 3: "Has IDC Fund II hit a 2x MOIC yet?"

```python
result = get_fund_overview(fund_name="IDC Ventures II")
# → aggregate.moic = 1.31  (= total_fv_usd / total_cost_usd)
# Answer: not yet.
```

### Example 4: "What companies in fintech LatAm are still active?"

```python
result = list_companies(status="Active", industry="fintech")
# → returns ~25 rows, filter by country in your prompt if needed
```

### Example 5: "Compare valuations of all my Series B companies"

```python
result = query_supabase("""
  SELECT c.startup_name, v.quarter, v.final_valuation_usd, v.series_name
  FROM valuations v
  JOIN companies c ON c.id = v.company_id
  WHERE v.quarter = '2026-Q1'
    AND v.series_name ILIKE '%series b%'
  ORDER BY v.final_valuation_usd DESC NULLS LAST
""")
```

### Example 6: "What was discussed about the Coru CN extension by email?"

```python
result = search_idc(
    query="CN extension convertible note",
    company="Coru",
    only_conversations=True,
    prefer_recent=True,
    min_similarity=-1,
    k=10,
)
```
