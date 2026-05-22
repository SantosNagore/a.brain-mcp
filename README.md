# mcp-rag — A.brain

MCP server (streamable-http, OAuth 2.1 + PKCE) que expone los corpus RAG y los datos estructurados del fondo como tools — accesible desde Claude Code, Claude Desktop, Claude.ai web y la app móvil.

## Tools expuestos

| Tool | Cubre | Backend |
|---|---|---|
| `search_idc` | 781.728 chunks de docs IDC (SharePoint + emails) | Supabase `rag_idc.chunks` — halfvec(3072) |
| `search_football` | 13.214 sports + 264 inbox chunks | Supabase `rag_football.*` — vector(2000) + vector(1536) |
| `search_legal` | UK case (`themis.chunks_inbox`) | Postgres local (themis), MiniLM 384d + OpenAI small 1536d |
| `get_company`, `list_companies`, `get_company_valuation`, `get_company_cap_table` | Datos estructurados del CFO | Supabase `public.*` |
| `get_fund_overview`, `get_fund_position`, `get_fund_transactions`, `list_lps` | Holdings + posiciones por fondo | Supabase `public.*` |
| `query_supabase` | SQL libre (read-only via rol `mcp_readonly`) | Supabase |

Cada tool embebe la query con el modelo correcto y devuelve top-k por cosine similarity, con cita inline al archivo fuente.

## Cobertura actual (al 2026-05-22)

- 47 portfolio companies, 22.483 archivos distintos
- Categorías: Operations, Legal, Investor Relations, Board & Governance, Capital Raise, Financial Reporting, Deal & M&A, HR
- Top companies por volumen: RecargaPay (198k chunks), Axela (80k), CookUnity (75k), Hastee (72k), Novopayments (64k), TradeShift (46k)
- 1.645 chunks (0.21%) irrecuperables del origen Chroma — concentrados en 5 archivos Excel de updates mensuales de RecargaPay con cobertura parcial pero el doc maestro 100% íntegro

---

## Modelo de acceso

Solo entran usuarios que el admin invita:
1. Generar invitation-token con `scripts/make-invite alice`
2. Mandárselo al usuario por Telegram (URL + token)
3. El usuario lo pega **una vez** en la página de login → su Claude app queda autenticada por 90 días
4. Para revocar: `scripts/revoke-invite alice` (o editar `invitations.json` directamente)

Adicionalmente, el OAuth flow usa **Microsoft Entra ID** para validar que el email sea `@again.capital` (allowlist en `allowed_emails.json`). Doble check.

---

## Deploy

### Producción actual (santos server + Supabase)

El runtime corre en el server `santos` (Minisforum, Ubuntu 24.04) como container Docker, expuesto en `mcp.psn365.fit` via Caddy + Cloudflare Tunnel. La data vive en Supabase EU-west-1.

```bash
cd ~/core/mcp-rag
docker compose up -d --build
docker logs mcp-rag --tail 30
# Esperar: "A.brain MCP listening on 0.0.0.0:8650 (public=https://mcp.psn365.fit)"
```

**Caddy + Cloudflare Tunnel ya están configurados** para `mcp.psn365.fit`. Cualquier push al main del repo + rebuild del container hace deploy.

El watchdog `watts` (systemd) reinicia el container si se cae.

### Deploy externo (futuro — cuando se decida)

**Setup inicial en Render:**
1. New Web Service → conectar repo `SantosNagore/mcp-rag` branch `main`
2. Region: **Frankfurt** (closer to Supabase EU-west-1)
3. Instance: **Starter** ($7/mes, 512 MB RAM, 0.5 vCPU)
4. Runtime: Docker (autodetect del Dockerfile)

**Environment variables (Render dashboard → Environment):**

| Key | Valor | Notas |
|---|---|---|
| `OPENAI_API_KEY` | sk-... | Obligatorio |
| `SUPABASE_DSN` | postgresql://... | Rol `mcp_readonly` para tools normales |
| `FOOTBALL_PG_DSN` | mismo que SUPABASE_DSN | El código filtra por schema |
| `LEGAL_PG_DSN` | postgresql://... | Sigue apuntando a themis local (o vacío para skip) |
| `JWT_SECRET` | random 96-hex | Generar nuevo: `openssl rand -hex 48` |
| `MICROSOFT_TENANT_ID` | UUID | De Azure portal |
| `MICROSOFT_CLIENT_ID` | UUID | Idem |
| `MICROSOFT_CLIENT_SECRET` | string | Idem |
| `PUBLIC_URL` | `https://mcp.psn365.fit` | Dominio público final |
| `HOST` | `0.0.0.0` | Bind interno |
| `PORT` | `8650` | Render le pasa $PORT también; usar este si no |
| `IDC_EMBED_DIM` | `3072` | Default OK |
| `LOG_LEVEL` | `INFO` | Default OK |
| `RL_PER_MIN` | `30` | Default OK |
| `RL_PER_DAY` | `1000` | Default OK |
| `RL_GLOBAL_PER_DAY` | `10000` | Default OK |
| `INVITATIONS_FILE` | `/app/invitations.json` | Path del secret file |
| `ALLOWED_EMAILS_FILE` | `/app/allowed_emails.json` | Idem |

**Secret files (Render → Settings → Secret Files):**
- `/app/invitations.json` — contenido del archivo local
- `/app/allowed_emails.json` — contenido del archivo local

**Custom domain:**
1. Render → Settings → Custom Domains → Add `mcp.psn365.fit`
2. Render te da un CNAME target (ej. `mcp-rag-xxxx.onrender.com`)
3. En Cloudflare DNS de `psn365.fit` → reemplazar el CNAME existente de `mcp` para que apunte al de Render
4. Esperar 5-10 min para propagation + SSL cert auto-issued

### Desarrollo local (otra máquina)

Para correr el MCP en tu propia máquina (debugging, contribuir desde un PR):

```bash
git clone https://github.com/SantosNagore/mcp-rag
cd mcp-rag
cp .env.example .env   # editar con los DSNs y secrets
docker compose up -d --build
docker logs mcp-rag --tail 30
```

Apuntando a Supabase de producción con rol `mcp_readonly` no es destructivo (read-only).

---

## Gestión de usuarios

```bash
# Invitar (genera token, lo copiás y mandás)
./scripts/make-invite alice "amiga de la facu"

# Revocar (borra el token; access-tokens activos siguen hasta TTL 90d)
./scripts/revoke-invite alice

# Invalidar TODO inmediatamente
# 1) Rotar JWT_SECRET en Render dashboard
# 2) Render reinicia el servicio automáticamente
```

El usuario recibe:
> URL: `https://mcp.psn365.fit/mcp`
> Token: `a1b2c3d4...`

### Cómo el usuario lo conecta

**Claude móvil / claude.ai web:**
1. Settings → Connectors → Add custom connector
2. Pegar `https://mcp.psn365.fit/mcp`
3. La app abre el browser → "Pega tu token de invitación" → pegás → "Entrar"
4. Vuelve a la app autenticado. Aparecen las tools.

**Claude Code / Desktop:**
```bash
claude mcp add --transport http a-brain https://mcp.psn365.fit/mcp
# Al primer uso abre el browser para OAuth — pegás el token una vez.
```

---

## Architecture decisions

- **Read-only**: este servicio NUNCA escribe. Para ingestar nuevos docs/mails, usar `rag-ingest` (worker separado).
- **JWT-based auth con invitations**: cada usuario tiene su token único; rotando `JWT_SECRET` revocás todo de golpe. No hay refresh tokens.
- **`invitations.json` hot-reload**: cambios se aplican en el siguiente login intento. No hace falta restart.
- **Supabase pgvector con halfvec(3072) para IDC**: pgvector ≥ 0.7. HNSW index para queries sub-segundo.
- **Embedding model = storage model**: si cambia el modelo de un corpus, hay que re-embedear toda la tabla.

---

## Operaciones comunes

### Verificar salud
```bash
curl -s https://mcp.psn365.fit/.well-known/oauth-authorization-server | jq .
```

### Stats de uso (Render logs)
Buscar en Render dashboard → Logs:
- `tool_call name=` → qué tools se llaman
- `rate_limit` → si hay throttling

### Reindexar un usuario perdido
1. Confirmar que `allowed_emails.json` lo incluye
2. Regenerar invitation token con `scripts/make-invite`

### Migración inicial Chroma → Supabase (one-time, ya hecha)
Ver `scripts/migrate_chroma_to_supabase.py` (snapshot histórico, no debería volver a correrse).

---

## Roadmap pendiente

- [ ] **rag-ingest a Supabase**: hoy escribe a Chroma local. Adaptar para que escriba a `rag_idc.chunks` directamente.
- [ ] **Recovery de 1.645 chunks rotos**: re-procesar 5 archivos Excel de RecargaPay si se decide.
- [ ] **Decisión sobre legal**: migrar `themis` a Supabase o mantenerlo aislado.
- [ ] **Org GitHub formal**: cuando el equipo se involucre, mover repo de `SantosNagore/` a `again-capital/`.

---

## Soporte

- Owner técnico actual: Santos (psantosnagore@gmail.com)
- Repo: https://github.com/SantosNagore/mcp-rag
- Supabase: proyecto del CFO (Pro tier + 16GB disk)
- Render: cuenta personal de Santos (transferible)
