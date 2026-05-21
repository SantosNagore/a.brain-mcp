# mcp-rag

MCP server (streamable-http, OAuth 2.1 + PKCE) que expone los 3 corpus RAG de Santos como tools — accesible desde Claude Code, Claude Desktop, Claude.ai web y la app móvil.

| Tool | Cubre | Embedding model |
|---|---|---|
| `search_legal` | `themis.chunks` (UK case, 49k) + `themis.chunks_inbox` (rag-ingest) | all-MiniLM-L6-v2 (384d) + OpenAI 3-small (1536d) |
| `search_football` | `santos_v5.sports_chunks` (13k) + `santos_v5.football_inbox_chunks` (rag-ingest) | OpenAI 3-large @ dim=2000 + OpenAI 3-small (1536d) |
| `search_idc` | Chroma `idcv_fund_intelligence` (~418k) | OpenAI 3-large (3072d) |

Cada tool embebe la query con el modelo correcto, queryea ambas tablas/colecciones de su dominio, y devuelve el top-k mergeado por cosine similarity.

## Modelo de acceso

Solo entran usuarios que **vos** invitás:
1. Generás un invitation-token con `scripts/make-invite alice`
2. Se lo mandás al usuario por Telegram (URL + token)
3. El usuario lo pega **una vez** en la página de login → su Claude app queda autenticada (90 días)
4. Para revocar: `scripts/revoke-invite alice` (o editar `invitations.json` directamente)

Identidad = invitation-token. No hay signups, ni passwords, ni Google sign-in. Vos sos el bouncer.

---

## Setup inicial

### 1. Variables de entorno

```bash
cd ~/core/mcp-rag
cp .env.example .env

# Generar JWT secret (firma de tokens OAuth):
echo "JWT_SECRET=$(openssl rand -hex 48)" >> .env

# Pegar passwords reales:
docker exec rag-ingest env | grep DSN   # copia LEGAL_PG_DSN y FOOTBALL_PG_DSN
```

### 2. Build & up

```bash
docker compose up -d --build   # ~3-5 min primera vez (sentence-transformers + chromadb)
docker logs mcp-rag --tail 30
# Esperás ver: "A.brain MCP listening on 0.0.0.0:8650  (public=https://mcp.psn365.fit)"
```

### 3. Exponer en `mcp.psn365.fit`

**Caddy** — agregar al `/etc/caddy/Caddyfile`:
```caddy
mcp.psn365.fit {
    reverse_proxy 127.0.0.1:8650
}
```
Luego: `sudo systemctl reload caddy`.

**Cloudflared** — agregar al `/etc/cloudflared/config.yml`, dentro de la lista `ingress:`, **antes** del catch-all:
```yaml
  - hostname: mcp.psn365.fit
    service: https://localhost:443
    originRequest:
      noTLSVerify: true
```
Y un DNS record en Cloudflare:
```bash
cloudflared tunnel route dns <tunnel-id> mcp.psn365.fit
sudo systemctl restart cloudflared
```

### 4. Verificar la exposición

```bash
curl -s https://mcp.psn365.fit/.well-known/oauth-authorization-server | python3 -m json.tool
# debería devolver el JSON con authorization_endpoint, token_endpoint, etc.
```

---

## Invitar usuarios

```bash
~/core/mcp-rag/scripts/make-invite alice "amiga de la facu"
# imprime el token, lo copiás y lo mandás por Telegram

~/core/mcp-rag/scripts/revoke-invite alice
# borra el token; los access-tokens ya emitidos siguen válidos hasta su TTL (90d)
# Para invalidar TODO de golpe: rotá JWT_SECRET en .env y reiniciá mcp-rag.
```

El usuario recibe:
> Hola, te invito al RAG de Santos.
> URL: `https://mcp.psn365.fit/mcp`
> Token: `a1b2c3d4...`

## Cómo el usuario lo conecta (Claude app)

### Claude móvil / claude.ai web
1. **Settings → Connectors → Add custom connector**
2. Pegar `https://mcp.psn365.fit/mcp`
3. La app abre el browser → ve la página "Pega tu token de invitación" → pega el token → "Entrar"
4. Browser vuelve a la app, ya autenticado. Aparecen las 3 tools.

### Claude Code / Claude Desktop
```bash
claude mcp add --transport http a-brain https://mcp.psn365.fit/mcp
# Al primer uso te abre el browser para el flow OAuth — pegás el token una vez.
```

### Vos mismo desde tu máquina (saltea OAuth, opcional)
Para tu propio uso interno desde el server podés bypasear OAuth conectando a `127.0.0.1:8650/mcp` y emitiéndote un token manual via /authorize. O simplemente usá el flow normal como cualquier otro usuario.

---

## Networks

El container joinea 3 networks (igual que rag-ingest):
- `core-net` — futura comunicación con otros servicios del core
- `stones-core` — para llegar a `stones-wood` (santos_v5)
- `bonham-internal` (alias de `themis_bonham-internal`) — para llegar a `stones-bonham-db` (themis)

## Lo que NO cubre

- `football_news_embeddings` (768d, 160 filas, modelo desconocido)
- `football_card_embeddings` (151 filas, idem)

Ambos son del santos-brain monolítico ya muerto. Si querés sumarlos, hay que identificar primero qué modelo los produjo.

## Limites / decisiones de diseño

- **JWT en memoria de claves**: rotando `JWT_SECRET` revocás todo. No hay revocation list per-token.
- **No refresh tokens**: cuando se vence el access-token (90d), el usuario vuelve a pegar el invitation token. Sencillo.
- **Read-only**: este servicio NUNCA escribe a las DBs ni a Chroma. Para ingestar seguís usando `rag-ingest`.
- **`invitations.json` hot-reload**: cualquier cambio se toma en el siguiente intento de login. No hace falta restart.
