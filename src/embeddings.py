"""Query embedding helpers.

Each store uses a different embedding model. We expose three async functions:

  embed_openai_small(q)   → 1536d, text-embedding-3-small
  embed_openai_large(q, dim)  → up to 3072d, text-embedding-3-large (dimensions=dim)
  embed_minilm(q)         → 384d, sentence-transformers/all-MiniLM-L6-v2 (normalized)

The MiniLM model is loaded once at first use and reused (it's ~90MB).
"""
from __future__ import annotations

import asyncio
from functools import lru_cache

from openai import AsyncOpenAI
from sentence_transformers import SentenceTransformer

from .config import OPENAI_API_KEY

_openai = AsyncOpenAI(api_key=OPENAI_API_KEY)


async def embed_openai_small(text: str) -> list[float]:
    r = await _openai.embeddings.create(model="text-embedding-3-small", input=text)
    return r.data[0].embedding


async def embed_openai_large(text: str, dim: int = 3072) -> list[float]:
    kwargs: dict = {"model": "text-embedding-3-large", "input": text}
    if dim != 3072:
        kwargs["dimensions"] = dim
    r = await _openai.embeddings.create(**kwargs)
    return r.data[0].embedding


@lru_cache(maxsize=1)
def _minilm() -> SentenceTransformer:
    return SentenceTransformer("all-MiniLM-L6-v2")


async def embed_minilm(text: str) -> list[float]:
    model = _minilm()
    # encode is sync; offload to a thread so we don't block the event loop.
    vec = await asyncio.to_thread(model.encode, text, True)
    return vec.tolist()
