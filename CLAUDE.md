# mcp-rag — agent notes

Servicio del core. MCP server (streamable-http) que expone los 3 corpus RAG.

## Reglas

1. **NO meter código de mcp-rag dentro de los agents** (`~/coach/`, `~/football/`, etc). Esto es transversal por diseño — vive en `~/core/`.
2. **READ-ONLY**: este servicio NUNCA escribe a las DBs ni a Chroma. Si necesitás ingestar, usar `rag-ingest`.
3. **Embedding models están atados al schema**:
   - Si cambia el modelo de un corpus, hay que re-embeddear toda la tabla, no solo cambiar acá.
   - El modelo de query DEBE coincidir con el modelo con que se escribió la tabla.
4. **No agregar tools sin agregar un store**. Cada nuevo corpus = nuevo `stores/<name>.py` con su propio embedding pipeline.

## Para sumar un corpus nuevo

1. Identificar el embedding model + dim de la tabla destino.
2. Crear `src/stores/<name>.py` con clase que implemente `setup()`, `close()`, `search(query, k)`.
3. Si el modelo no existe en `src/embeddings.py`, agregarlo (y, si es sentence-transformer, pre-pull en el Dockerfile).
4. Exportar en `src/stores/__init__.py`.
5. Agregar `@mcp.tool() async def search_<name>` en `src/server.py` con docstring.
6. Documentar en `README.md`.

## Networks

Mismo setup que rag-ingest. Si cambia el nombre del compose project de `~/legal/`, hay que actualizar el `name:` de `bonham-internal` en `docker-compose.yml`.
