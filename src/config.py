from __future__ import annotations

import os
import secrets
from dotenv import load_dotenv

load_dotenv()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
LEGAL_PG_DSN = os.environ.get("LEGAL_PG_DSN", "")
FOOTBALL_PG_DSN = os.environ.get("FOOTBALL_PG_DSN", "")

SUPABASE_DSN = os.environ.get("SUPABASE_DSN", "")

IDC_EMBED_DIM = int(os.environ.get("IDC_EMBED_DIM", os.environ.get("CHROMA_FALLBACK_DIM", "3072")))
CHROMA_FALLBACK_DIM = IDC_EMBED_DIM  # legacy alias kept for import compat

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8650"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# OAuth / public exposure
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://mcp.psn365.fit").rstrip("/")
JWT_SECRET = os.environ.get("JWT_SECRET") or secrets.token_urlsafe(48)
INVITATIONS_FILE = os.environ.get("INVITATIONS_FILE", "/app/invitations.json")
OAUTH_CODE_TTL = int(os.environ.get("OAUTH_CODE_TTL", "600"))            # 10 min
OAUTH_ACCESS_TTL = int(os.environ.get("OAUTH_ACCESS_TTL", "7776000"))    # 90 days

# Rate limits (per user unless noted). Tune via .env.
RL_PER_MIN = int(os.environ.get("RL_PER_MIN", "30"))             # burst
RL_PER_DAY = int(os.environ.get("RL_PER_DAY", "1000"))           # per-user daily
RL_GLOBAL_PER_DAY = int(os.environ.get("RL_GLOBAL_PER_DAY", "10000"))  # whole server

# Microsoft Entra ID OAuth (identity provider for the @again.capital allowlist).
MICROSOFT_TENANT_ID = os.environ.get("MICROSOFT_TENANT_ID", "")
MICROSOFT_CLIENT_ID = os.environ.get("MICROSOFT_CLIENT_ID", "")
MICROSOFT_CLIENT_SECRET = os.environ.get("MICROSOFT_CLIENT_SECRET", "")
ALLOWED_EMAILS_FILE = os.environ.get("ALLOWED_EMAILS_FILE", "/app/allowed_emails.json")
