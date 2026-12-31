import os
import re
import json
import asyncio
import logging
import contextvars
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

import asyncpg
import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.middleware import Middleware as StarletteMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

# ─── Configuration ───────────────────────────────────────────────────────

DATABASE_URL = os.environ["DATABASE_URL"]
# Only needed for OpenAI embeddings and AI metadata extraction. Without it,
# metadata extraction is skipped.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
RRF_K = int(os.environ.get("RRF_K", "60"))
# Vector rank an all-terms keyword match needs in order to count (see search_memory).
ALL_TERMS_GATE = 10

# Similarity thresholds are model-specific: cosine scales differ between
# embedders. Defaults suit text-embedding-3-small; nomic-embed-text runs
# higher (duplicate 0.975, related 0.90 — calibrated 2026-09-29).
DUPLICATE_THRESHOLD = float(os.environ.get("DUPLICATE_THRESHOLD", "0.95"))
FIND_RELATED_THRESHOLD = float(os.environ.get("FIND_RELATED_THRESHOLD", "0.85"))
# find_related looks at each memory's K nearest neighbours (via the HNSW index)
# rather than every pair, so work grows O(n·K) instead of O(n²). A pair is only
# missed when both sides already have K closer neighbours above the threshold.
FIND_RELATED_NEIGHBORS = max(1, min(100, int(os.environ.get("FIND_RELATED_NEIGHBORS", "10"))))
# A store returns the earlier memories at or above this similarity, so the
# session that wrote an outcome can close the plan it finishes while it still
# knows the answer. 0 turns it off. For nomic, 0.85 is the memory gardener's
# cut and returned ~1.4 memories per store over a week (2026-10-24).
RELATED_ON_STORE_THRESHOLD = float(os.environ.get("RELATED_ON_STORE_THRESHOLD", "0.85"))
RELATED_ON_STORE_LIMIT = 5
# search_memory sets weak_match when no result reaches this similarity and none
# matched an identifier. It depends on the embedding model, so it's off (0)
# until set.
WEAK_MATCH_THRESHOLD = float(os.environ.get("WEAK_MATCH_THRESHOLD", "0"))

# Embedding provider:
#   openai — any OpenAI-compatible /v1/embeddings API (default)
#   ollama — Ollama's native /api/embed, which accepts num_thread and reports
#            token counts, so truncated inputs can be flagged
EMBEDDING_PROVIDER = os.environ.get("EMBEDDING_PROVIDER", "openai").lower()
EMBEDDING_API_KEY = os.environ.get("EMBEDDING_API_KEY", OPENAI_API_KEY)
# Empty (as compose passes when unset) means the provider's default.
EMBEDDING_API_URL = os.environ.get("EMBEDDING_API_URL") or (
    "http://ollama:11434/api/embed" if EMBEDDING_PROVIDER == "ollama"
    else "https://api.openai.com/v1/embeddings"
)
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small")
# Asymmetric models (nomic, E5, BGE) expect task prefixes, e.g. nomic's
# "search_document: " / "search_query: ". Results degrade quietly without them.
EMBEDDING_DOC_PREFIX = os.environ.get("EMBEDDING_DOC_PREFIX", "")
EMBEDDING_QUERY_PREFIX = os.environ.get("EMBEDDING_QUERY_PREFIX", "")
# Ollama only: CPU threads per request, and the model's context in tokens
# (inputs reaching it were truncated).
EMBEDDING_NUM_THREAD = int(os.environ.get("EMBEDDING_NUM_THREAD", "0"))
EMBEDDING_MAX_TOKENS = int(os.environ.get("EMBEDDING_MAX_TOKENS", "2048"))
# Generous: Ollama serves one request at a time, so a 20-memory batch queues.
EMBEDDING_TIMEOUT = float(os.environ.get("EMBEDDING_TIMEOUT", "120"))

# Own handler rather than basicConfig: root at INFO would also surface every
# httpx request line. Without one, info/warning logs are silently dropped.
logger = logging.getLogger("memory-server")
logger.setLevel(logging.INFO)
_log_handler = logging.StreamHandler()
_log_handler.setFormatter(
    logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
)
logger.addHandler(_log_handler)
logger.propagate = False

# ─── Multi-Token Auth ───────────────────────────────────────────────────
# Build a mapping of token → forced source.
#   MCP_API_KEY          → primary key, no source override (None)
#   MCP_API_KEY_<NAME>   → scoped key, forces source to lowercase <NAME>
#
# Example: MCP_API_KEY_EXAMPLE=abc123 means token "abc123" forces source="example"

TOKEN_SOURCE_MAP: dict[str, str | None] = {}

_primary_key = os.environ.get("MCP_API_KEY", "")
if _primary_key:
    TOKEN_SOURCE_MAP[_primary_key] = None  # No source override

for key, value in os.environ.items():
    if key.startswith("MCP_API_KEY_") and value:
        source_name = key.removeprefix("MCP_API_KEY_").lower()
        if source_name in ("primary", "backfill"):
            raise RuntimeError(
                f"{key}: the name {source_name.upper()} is reserved for the "
                "event log (actors 'primary' and 'backfill')"
            )
        TOKEN_SOURCE_MAP[value] = source_name

logger.info(
    "Loaded %d API key(s): %s",
    len(TOKEN_SOURCE_MAP),
    ", ".join(
        f"{s or 'primary'}" for s in TOKEN_SOURCE_MAP.values()
    ),
)

# Context variable to carry the forced source from middleware → tool
auth_source_override: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "auth_source_override", default=None
)

# ─── Per-Key Tool Policy ────────────────────────────────────────────────
# Optional limits on a scoped key, by its <NAME>:
#   MCP_KEY_TOOLS_<NAME>=search_memory      → only these tools are listed or
#                                             callable (comma-separated)
#   MCP_KEY_TAGS_<NAME>=project-x           → every search is limited to
#                                             memories with these tags
# A key with no MCP_KEY_TOOLS_<NAME> keeps every tool. A restricted key can
# use /webhook/capture only if store_memory is among its tools.
#
# Tag limits hold only for tools that filter every read by tag, so a key
# with MCP_KEY_TAGS_<NAME> may list only TAG_SCOPED_TOOLS. Stores are not
# among them: the duplicate check and related_earlier search the whole
# table and return previews, which would leak memories outside the tag.
#
# The server refuses to start on a limit variable that matches no key, or
# on a tool name that isn't registered, so a typo can't fail open.

TAG_SCOPED_TOOLS = {"search_memory"}

# History shows deleted and edited text, and restore brings it back, so a
# scoped key gets these only when MCP_KEY_TOOLS_<NAME> lists them.
OPT_IN_TOOLS = {"memory_history", "restore_memory"}


def _env_list(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


KEY_TOOL_POLICY: dict[str, set[str]] = {}
KEY_TAG_SCOPE: dict[str, list[str]] = {}

_scoped_names = {s.upper() for s in TOKEN_SOURCE_MAP.values() if s}
for _var in os.environ:
    for _prefix in ("MCP_KEY_TOOLS_", "MCP_KEY_TAGS_"):
        if _var.startswith(_prefix) and _var.removeprefix(_prefix) not in _scoped_names:
            raise RuntimeError(
                f"{_var} matches no MCP_API_KEY_<NAME> key (names are upper case)"
            )

for _source in {s for s in TOKEN_SOURCE_MAP.values() if s}:
    _tools = _env_list(f"MCP_KEY_TOOLS_{_source.upper()}")
    _tags = _env_list(f"MCP_KEY_TAGS_{_source.upper()}")
    if _tags and not _tools:
        raise RuntimeError(
            f"MCP_KEY_TAGS_{_source.upper()} needs MCP_KEY_TOOLS_{_source.upper()}: "
            "a tag limit only holds for tools that filter by tag"
        )
    if _tags and not set(_tools) <= TAG_SCOPED_TOOLS:
        raise RuntimeError(
            f"MCP_KEY_TAGS_{_source.upper()} is set, so MCP_KEY_TOOLS_{_source.upper()} "
            f"may list only {sorted(TAG_SCOPED_TOOLS)}"
        )
    if _tools:
        KEY_TOOL_POLICY[_source] = set(_tools)
        logger.info("Key %s limited to tools: %s", _source, ", ".join(sorted(_tools)))
    if _tags:
        KEY_TAG_SCOPE[_source] = _tags
        logger.info("Key %s limited to tags: %s", _source, ", ".join(_tags))


def _allowed_tools() -> set[str] | None:
    """Tools the current request's key may use; None means all of them."""
    source = auth_source_override.get()
    return KEY_TOOL_POLICY.get(source) if source else None


def _may_use(name: str) -> bool:
    """Whether the current request's key may list and call this tool."""
    allowed = _allowed_tools()
    if allowed is not None:
        return name in allowed
    return auth_source_override.get() is None or name not in OPT_IN_TOOLS


def _merge_tags(tags: object, scope: list[str]) -> list[str]:
    tags = _coerce_json_list(tags)
    given = [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []
    return given + [t for t in scope if t not in given]


class KeyPolicyMiddleware(Middleware):
    """Applies MCP_KEY_TOOLS_<NAME> and MCP_KEY_TAGS_<NAME> to scoped keys."""

    async def on_list_tools(self, context, call_next):
        return [t for t in await call_next(context) if _may_use(t.name)]

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        if not _may_use(name):
            raise ToolError(f"This key may not call {name}")
        scope = KEY_TAG_SCOPE.get(auth_source_override.get() or "")
        if scope:
            args = dict(context.message.arguments or {})
            args["tags"] = _merge_tags(args.get("tags"), scope)
            context = context.copy(
                message=context.message.model_copy(update={"arguments": args})
            )
        return await call_next(context)

# ─── Authentication Middleware (Starlette layer) ────────────────────────


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Validates Bearer token at the HTTP layer, before FastMCP processes the request.

    Supports multiple API keys with per-key source overrides.
    Works around a FastMCP bug where get_http_headers() returns stale/missing
    headers during tool execution with the Streamable HTTP transport.
    See: https://github.com/jlowin/fastmcp/issues/1233
    """

    async def dispatch(self, request: Request, call_next):
        # Skip auth for health checks / OPTIONS preflight
        if request.method == "OPTIONS" or request.url.path == "/health":
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                {"error": "Unauthorized: missing or malformed Bearer token"},
                status_code=401,
            )

        token = auth_header.removeprefix("Bearer ").strip()
        if token not in TOKEN_SOURCE_MAP:
            return JSONResponse(
                {"error": "Unauthorized: invalid API key"}, status_code=401
            )

        # Set the source override for this request's async context
        auth_source_override.set(TOKEN_SOURCE_MAP[token])
        return await call_next(request)


# ─── MCP Server ──────────────────────────────────────────────────────────

mcp = FastMCP(
    "Memory Server",
    instructions=(
        "Personal semantic memory layer. Store and search memories across all your AI tools. "
        "When storing, pass action_items only for concrete follow-ups the user still has to do "
        "(most memories have none), and memory_type when it's clear. "
        "A store may return related_earlier: earlier memories close to the new one. If the new "
        "memory finishes or changes one of them, fix it in the same turn: resolve_action_items "
        "with evidence_id set to the new memory's id for items it completes, and update_memory "
        "with a dated first line (\"STATUS YYYY-MM-DD: shipped, see <id>\") where its text now "
        "reads as open or wrong. Leave them alone when they are merely related."
    ),
)
mcp.add_middleware(KeyPolicyMiddleware())

# ─── Database Pool ───────────────────────────────────────────────────────

db_pool: asyncpg.Pool | None = None
_http_client: httpx.AsyncClient | None = None


async def get_pool() -> asyncpg.Pool:
    global db_pool
    if db_pool is None:
        db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    return db_pool


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(
            headers={"Content-Type": "application/json"},
            timeout=30.0,
        )
    return _http_client


# ─── Embedding Helper ───────────────────────────────────────────────────


async def get_embedding(text: str, kind: str = "doc") -> tuple[list[float], bool]:
    """Embed text via the configured provider.

    kind is "doc" for stored content and "query" for searches; it selects the
    task prefix. Returns (vector, truncated). truncated is only ever True for
    Ollama, which reports how many tokens it consumed.
    """
    prefix = EMBEDDING_QUERY_PREFIX if kind == "query" else EMBEDDING_DOC_PREFIX
    client = get_http_client()

    if EMBEDDING_PROVIDER == "ollama":
        # No auth header: Ollama has none, and EMBEDDING_API_KEY defaults to
        # the OpenAI key, which shouldn't be sent anywhere else.
        body = {"model": EMBEDDING_MODEL, "input": prefix + text, "truncate": True}
        if EMBEDDING_NUM_THREAD:
            body["options"] = {"num_thread": EMBEDDING_NUM_THREAD}
        response = await client.post(EMBEDDING_API_URL, json=body, timeout=EMBEDDING_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        return data["embeddings"][0], data.get("prompt_eval_count", 0) >= EMBEDDING_MAX_TOKENS

    response = await client.post(
        EMBEDDING_API_URL,
        headers={"Authorization": f"Bearer {EMBEDDING_API_KEY}"},
        json={"model": EMBEDDING_MODEL, "input": prefix + text},
        timeout=EMBEDDING_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    return data["data"][0]["embedding"], False


def _embedding_meta(meta: dict, truncated: bool) -> dict:
    """Record (or clear) the truncation flag in a memory's metadata."""
    if truncated:
        meta["embedding"] = {"truncated": True, "max_tokens": EMBEDDING_MAX_TOKENS}
    else:
        meta.pop("embedding", None)
    return meta


async def check_embedding_config() -> None:
    """Refuse to start if the configured embedder doesn't match the stored vectors.

    Vectors from different models are incompatible, and a mismatch fails
    silently: searches still return results, just meaningless ones. Two checks:
    the probe vector's length must equal the column's vector(N), and no row
    may carry a different embedding_model. If the embedder is unreachable the
    check is skipped (logged) so the server can still serve reads. It also
    refuses to start if the memory_events table is missing.
    """
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        if await conn.fetchval("SELECT to_regclass('memory_events')") is None:
            raise SystemExit("memory_events is missing: run migrations/003-memory-events.sql")
        dims = await conn.fetchval(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = 'memories'::regclass AND attname = 'embedding'"
        )
        try:
            others = await conn.fetch(
                "SELECT embedding_model, COUNT(*) AS n FROM memories "
                "WHERE embedding_model IS DISTINCT FROM $1 GROUP BY embedding_model",
                EMBEDDING_MODEL,
            )
        except asyncpg.UndefinedColumnError:
            raise SystemExit(
                "memories.embedding_model is missing: run migrations/001-embedding-model.sql"
            )
    finally:
        await conn.close()

    if others:
        found = ", ".join(f"{r['embedding_model'] or 'unrecorded'} ({r['n']})" for r in others)
        raise SystemExit(
            f"EMBEDDING_MODEL is {EMBEDDING_MODEL!r} but stored rows were embedded "
            f"by: {found}. Re-embed them (see migrations/) or fix the config."
        )

    try:
        probe, _ = await get_embedding("dimension probe")
    except Exception as e:
        logger.warning("Embedding check skipped, embedder unreachable: %s", e)
        return
    finally:
        # The HTTP client is bound to this event loop; drop it.
        global _http_client
        if _http_client is not None:
            await _http_client.aclose()
            _http_client = None
    if len(probe) != dims:
        raise SystemExit(
            f"{EMBEDDING_MODEL} returns {len(probe)} dimensions but the "
            f"embedding column is vector({dims})."
        )
    logger.info("Embedding config OK: %s, %d dims", EMBEDDING_MODEL, dims)


# ─── AI Metadata Extraction ─────────────────────────────────────────────


async def extract_metadata(content: str) -> dict:
    """Call GPT-4o-mini to extract structured metadata from content.

    Best-effort: returns {} on any failure. Never blocks storage.
    Skipped entirely when no OpenAI key is configured.
    """
    if not OPENAI_API_KEY:
        return {}
    try:
        client = get_http_client()
        response = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={
                "model": "gpt-4o-mini",
                "response_format": {"type": "json_object"},
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You extract structured metadata from text. "
                            "Respond with JSON containing:\n"
                            '- "type": one of "observation", "task", "idea", "reference", "person_note"\n'
                            '- "topic_tags": 1-3 short lowercase tags (e.g. ["meeting", "acme-corp"])\n'
                            '- "entities": {"people": [], "places": [], "organizations": []}\n'
                            '- "action_items": list of actionable items (empty list if none)\n'
                            "Be concise. Tags should be kebab-case."
                        ),
                    },
                    {"role": "user", "content": content},
                ],
            },
            timeout=15.0,
        )
        response.raise_for_status()
        data = response.json()
        return json.loads(data["choices"][0]["message"]["content"])
    except Exception as e:
        logger.warning("Metadata extraction failed: %s", e)
        return {}


# ─── MCP Parameter Coercion ─────────────────────────────────────────────
# Some MCP clients (including Claude Code) double-serialise structured
# parameters, sending '["a","b"]' (a JSON string) instead of ["a","b"]
# (a native array).  Pydantic BeforeValidators intercept the raw value
# before type-checking, so JSON strings are transparently parsed.

from pydantic import BeforeValidator


def _coerce_json_list(v: object) -> object:
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return v


def _coerce_json_dict(v: object) -> object:
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return v


TagList = Annotated[list[str] | None, BeforeValidator(_coerce_json_list)]
MetaDict = Annotated[dict | None, BeforeValidator(_coerce_json_dict)]
MemoryList = Annotated[list[dict], BeforeValidator(_coerce_json_list)]
IntList = Annotated[list[int], BeforeValidator(_coerce_json_list)]
StrList = Annotated[list[str], BeforeValidator(_coerce_json_list)]


# ─── JSON Encoder ────────────────────────────────────────────────────────


class MemoryEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, UUID):
            return str(obj)
        if isinstance(obj, datetime):
            return obj.isoformat()
        return super().default(obj)


# ─── Shared Storage Implementation ──────────────────────────────────────

# A malformed client tool call can swallow the rest of its arguments into
# `content` (e.g. "...text</content>\n<parameter name="source">claude-code").
# The memory is then stored with default source/tags and markup in its text,
# so reject it and let the client retry instead of storing it silently.
TOOL_MARKUP = re.compile(r"</(?:content|invoke|parameter)>|<(?:parameter|invoke) name=")


def _markup_error(content: str) -> dict | None:
    m = TOOL_MARKUP.search(content)
    if not m:
        return None
    return {
        "status": "error",
        "error": (
            f"content contains tool-call markup ({m.group(0)!r} at offset {m.start()}): "
            "the call was malformed and later arguments ended up inside content. "
            "Retry with source/tags/metadata passed as separate arguments."
        ),
    }



MEMORY_TYPES = ("observation", "task", "decision", "idea", "reference", "person_note", "meeting")
MAX_ACTION_ITEMS, MAX_ACTION_ITEM_CHARS = 10, 300


def _client_ai_metadata(action_items: list | None, memory_type: str | None) -> dict | None:
    """Validate metadata supplied by the calling client.

    Returns None when the client supplied nothing, a {"status": "error"} dict
    on bad input, else the metadata.ai fields to store. Stored under the same
    keys the server-side extractor used, so resolve_action_items and
    weekly_review read both alike.
    """
    if action_items is None and memory_type is None:
        return None
    ai: dict = {"extracted_by": "client"}
    if memory_type is not None:
        memory_type = memory_type.strip().lower()
        if memory_type not in MEMORY_TYPES:
            return {"status": "error", "error": f"memory_type must be one of: {', '.join(MEMORY_TYPES)}"}
        ai["type"] = memory_type
    if action_items is not None:
        if not isinstance(action_items, list) or not all(isinstance(a, str) for a in action_items):
            return {"status": "error", "error": "action_items must be a list of strings"}
        items = [a.strip() for a in action_items if a.strip()]
        if len(items) > MAX_ACTION_ITEMS or any(len(a) > MAX_ACTION_ITEM_CHARS for a in items):
            return {"status": "error", "error": f"at most {MAX_ACTION_ITEMS} action_items of {MAX_ACTION_ITEM_CHARS} chars each"}
        ai["action_items"] = items
    return ai


def _apply_client_ai(meta: dict, client_ai: dict) -> None:
    """Merge client-supplied fields into meta["ai"] in place. New action items
    invalidate the old resolved indices, which pointed into the old list."""
    ai = meta.get("ai") or {}
    if "action_items" in client_ai and client_ai["action_items"] != ai.get("action_items"):
        ai.pop("resolved_indices", None)
        ai.pop("resolutions", None)
    ai.update(client_ai)
    meta["ai"] = ai


# The row as recorded in memory_events: everything except the embedding.
# migrations/003-memory-events.sql repeats this list for the backfill.
_SNAPSHOT_SQL = (
    "jsonb_build_object('id', id, 'content', content, 'source', source, "
    "'tags', to_jsonb(tags), 'metadata', metadata, 'created_at', created_at, "
    "'updated_at', updated_at, 'embedding_model', embedding_model)"
)


async def _record_event(conn, memory_id, op: str, before: str | None, after: str | None) -> None:
    """Append one event. Call inside the transaction that makes the change."""
    await conn.execute(
        "INSERT INTO memory_events (memory_id, op, actor, before, after) "
        "VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)",
        memory_id, op, auth_source_override.get() or "primary", before, after,
    )


async def _store_memory_impl(
    content: str,
    source: str = "manual",
    tags: list[str] | None = None,
    metadata: dict | None = None,
    force: bool = False,
    action_items: list | None = None,
    memory_type: str | None = None,
) -> dict:
    """Core storage logic shared by the MCP tool and webhook endpoint."""
    if err := _markup_error(content):
        return err
    client_ai = _client_ai_metadata(action_items, memory_type)
    if client_ai and client_ai.get("status") == "error":
        return client_ai

    # Apply source override from scoped API key (if any)
    forced_source = auth_source_override.get()
    if forced_source is not None:
        source = forced_source
    source = (source or "").strip().lower() or "manual"

    db = await get_pool()
    tags = [t.lower().strip() for t in (tags or [])]
    metadata = metadata or {}

    # Embed first — needed for the duplicate check below.
    embedding, truncated = await get_embedding(content, "doc")

    # Check for near-duplicate before spending on metadata extraction or inserting.
    if not force:
        existing = await db.fetchrow(
            """
            SELECT id, content, created_at,
                   1 - (embedding <=> $1::vector) AS similarity
            FROM memories
            ORDER BY embedding <=> $1::vector
            LIMIT 1
            """,
            str(embedding),
        )
        if existing and float(existing["similarity"]) >= DUPLICATE_THRESHOLD:
            return {
                "status": "duplicate_detected",
                "existing_id": str(existing["id"]),
                "similarity": round(float(existing["similarity"]), 4),
                "existing_content_preview": existing["content"][:200],
                "created_at": existing["created_at"].isoformat(),
            }

    # Not a duplicate. Metadata the client supplied wins; otherwise fall back
    # to server-side extraction, which is skipped without an OpenAI key.
    ai_metadata = client_ai if client_ai is not None else await extract_metadata(content)

    # Merge AI-generated tags with user-supplied tags (deduplicated)
    ai_tags = [t.lower().strip() for t in ai_metadata.pop("topic_tags", [])]
    merged_tags = list(dict.fromkeys(tags + ai_tags))

    # Store AI metadata under 'ai' key (never conflicts with user keys)
    if ai_metadata:
        metadata["ai"] = ai_metadata
    _embedding_meta(metadata, truncated)

    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"""
            INSERT INTO memories (content, embedding, embedding_model, source, tags, metadata)
            VALUES ($1, $2::vector, $3, $4, $5, $6::jsonb)
            RETURNING id, created_at, {_SNAPSHOT_SQL} AS snap
            """,
            content,
            str(embedding),
            EMBEDDING_MODEL,
            source,
            merged_tags,
            json.dumps(metadata),
        )
        await _record_event(conn, row["id"], "store", None, row["snap"])

    result = {
        "status": "stored",
        "id": str(row["id"]),
        "created_at": row["created_at"].isoformat(),
        "tags": merged_tags,
        "ai_metadata": ai_metadata if ai_metadata else None,
        "content_preview": content[:100],
    }
    if related := await _related_earlier(db, embedding, row["id"], row["created_at"]):
        result["related_earlier"] = related
    return result


async def _related_earlier(db: asyncpg.Pool, embedding: list[float], new_id, created_at) -> list[dict]:
    """Earlier memories close to a just-stored one, with their open action items.

    Best-effort: a failure here must not turn a successful store into an error.
    """
    if RELATED_ON_STORE_THRESHOLD <= 0:
        return []
    try:
        rows = await db.fetch(
            """
            SELECT id, content, created_at, metadata,
                   1 - (embedding <=> $1::vector) AS similarity
            FROM memories
            ORDER BY embedding <=> $1::vector
            LIMIT $2
            """,
            str(embedding),
            RELATED_ON_STORE_LIMIT + 1,  # +1: the new memory finds itself
        )
    except Exception:
        logger.exception("related_earlier lookup failed")
        return []
    related = []
    for r in rows:
        if r["id"] == new_id or r["created_at"] >= created_at:
            continue
        if r["similarity"] is None or float(r["similarity"]) < RELATED_ON_STORE_THRESHOLD:
            continue
        ai = (json.loads(r["metadata"]) if r["metadata"] else {}).get("ai") or {}
        item = {
            "id": str(r["id"]),
            "created_at": r["created_at"].isoformat(),
            "similarity": round(float(r["similarity"]), 4),
            "content_preview": r["content"][:200],
        }
        state = _action_item_state(ai.get("action_items") or [], ai.get("resolved_indices") or [], {})
        if state["open"]:
            item["open_action_items"] = state["open"]
        related.append(item)
    return related[:RELATED_ON_STORE_LIMIT]


# ─── Search Helpers ──────────────────────────────────────────────────────


def _is_ident(token: str) -> bool:
    """Identifier-like: 4+ chars and a letter+digit mix, or parts joined by
    _ . : /, or 3+ hyphenated parts (so "third-party" doesn't count)."""
    if len(token) < 4:
        return False
    if re.search(r"[A-Za-z]", token) and re.search(r"\d", token):
        return True
    if re.search(r"\w[_.:/]\w", token):
        return True
    return token.count("-") >= 2


def _ident_tokens(query: str) -> list[str]:
    words = (w.strip(",;()[]{}\"'?!`").rstrip(".") for w in query.split())
    return [w for w in words if _is_ident(w)]


def _ilike_pattern(token: str) -> str:
    """Substring pattern with ILIKE's wildcards (and escape) taken literally."""
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# ─── Tools ───────────────────────────────────────────────────────────────


@mcp.tool()
async def store_memory(
    content: str,
    source: str = "manual",
    tags: TagList = None,
    metadata: MetaDict = None,
    force: bool = False,
    action_items: TagList = None,
    memory_type: str | None = None,
) -> str:
    """
    Store a new memory with automatic semantic embedding.

    Args:
        content: The text content to remember. Be descriptive — this is what gets searched.
        source: The client or tool storing this, as one fixed name (e.g.
            'claude-code', 'mobile'). Not a session, date or project: use tags
            or metadata for those. Stored in lower case.
        tags: Optional list of tags for categorical filtering (e.g. ['project-x', 'decision']).
        metadata: Optional JSON metadata (e.g. {'project': 'website-redesign', 'priority': 'high'}).
        force: Skip duplicate detection and store regardless (default False).
        action_items: Concrete follow-ups the user still has to do, each a short
            imperative (e.g. ['Rotate the MCP API key']). Most memories have none:
            leave this out for observations, decisions, references, completed
            work, and plans you are only describing. These feed
            resolve_action_items and weekly_review. Up to 10.
        memory_type: One of observation, task, decision, idea, reference,
            person_note, meeting. Optional.

    Returns:
        Confirmation with the memory ID. May include related_earlier: earlier
        memories close to this one, with any open action items. If this memory
        finishes or changes one of them, resolve its items (evidence_id = this
        memory's id) or give it a dated STATUS first line via update_memory.
    """
    result = await _store_memory_impl(
        content, source, tags, metadata, force=force,
        action_items=action_items, memory_type=memory_type,
    )
    return json.dumps(result)


@mcp.tool()
async def store_memories(
    memories: MemoryList,
    force: bool = False,
) -> str:
    """
    Store multiple memories in one call. Each memory is processed concurrently.

    Args:
        memories: List of memory objects, each with 'content' (required) and optional
                  'source', 'tags', 'metadata', 'action_items' and 'memory_type'
                  fields (same meaning as in store_memory).
        force: Skip duplicate detection for all memories (default False).

    Returns:
        List of results (one per memory, in order).
    """
    if not memories or not isinstance(memories, list):
        return json.dumps({"error": "memories must be a non-empty list"})
    if len(memories) > 20:
        return json.dumps({"error": "Maximum 20 memories per batch"})

    async def _store_one(mem: dict) -> dict:
        content = mem.get("content")
        if not content or not isinstance(content, str):
            return {"status": "error", "error": "Missing or invalid 'content'"}
        try:
            return await _store_memory_impl(
                content=content,
                source=mem.get("source", "manual"),
                tags=mem.get("tags"),
                metadata=mem.get("metadata"),
                force=force,
                action_items=_coerce_json_list(mem.get("action_items")),
                memory_type=mem.get("memory_type"),
            )
        except Exception as e:
            return {"status": "error", "error": str(e), "content_preview": content[:100]}

    results = await asyncio.gather(*[_store_one(m) for m in memories])
    stored = sum(1 for r in results if r.get("status") == "stored")
    dupes = sum(1 for r in results if r.get("status") == "duplicate_detected")
    errors = sum(1 for r in results if r.get("status") == "error")

    return json.dumps({
        "summary": {"stored": stored, "duplicates": dupes, "errors": errors, "total": len(memories)},
        "results": list(results),
    }, cls=MemoryEncoder)


def _memory_result(row) -> dict:
    """A memory as reads return it, without what a reader can't use: resolved
    action items and their notes, and extraction bookkeeping."""
    meta = json.loads(row["metadata"]) if row["metadata"] else {}
    ai = meta.pop("ai", None) or {}
    meta.pop("embedding", None)
    result = {
        "id": str(row["id"]),
        "content": row["content"],
        "source": row["source"],
        "tags": row["tags"],
        "created_at": row["created_at"].isoformat(timespec="minutes"),
    }
    if ai.get("type"):
        result["memory_type"] = ai["type"]
    open_items = _action_item_state(ai.get("action_items") or [], ai.get("resolved_indices") or [], {})["open"]
    if open_items:
        result["open_action_items"] = open_items
    if meta:
        result["metadata"] = meta
    return result


def _search_result(row) -> dict:
    """One search hit: the memory plus how well it matched."""
    result = _memory_result(row)
    result["similarity"] = round(float(row["vector_score"]), 4)
    if row["keyword_mode"]:
        result["keyword_mode"] = row["keyword_mode"]
    return result


@mcp.tool()
async def search_memory(
    query: str,
    limit: int = 10,
    tags: TagList = None,
    source: str | None = None,
) -> str:
    """
    Hybrid search: semantic similarity fused with keyword matching. Finds memories
    by meaning, and also by exact terms (identifiers, error codes, names).

    Args:
        query: Natural language search query. Describe what you're looking for.
        limit: Maximum number of results to return (default 10, max 50).
        tags: Optional tag filter — only return memories with ALL of these tags.
        source: Optional source filter (e.g. 'claude-code').

    Returns:
        Matching memories, best first, with cosine similarity. keyword_mode is
        "identifier" when exact identifiers in the query matched, "all_terms"
        when every query term matched, and absent otherwise. open_action_items
        lists unresolved items by the index resolve_action_items takes.
        weak_match: true means nothing scored well, so the store may have no
        answer.
    """
    db = await get_pool()
    limit = min(limit, 50)
    embedding, _ = await get_embedding(query, "query")

    conditions = []
    candidates = max(limit * 4, 40)
    params = [str(embedding), limit, query, candidates]
    param_idx = 5

    if tags:
        conditions.append(f"tags @> ${param_idx}::text[]")
        params.append([t.lower().strip() for t in tags])
        param_idx += 1

    if source:
        conditions.append(f"source = ${param_idx}")
        params.append(source)
        param_idx += 1

    where_clause = ""
    if conditions:
        where_clause = "WHERE " + " AND ".join(conditions)

    # Hybrid search: a vector candidate list fused with a keyword list by
    # reciprocal rank fusion. The keyword list only admits strong matches;
    # OR-matching every term (2026-09-29, 514d403) let memories that merely
    # shared common words outvote the best vector hit, dropping paraphrase
    # MRR@10 from 0.808 to 0.734. The keyword list is now one of:
    #   identifier — the query has identifier-like tokens (hostnames, config
    #     keys, hashes, error codes): memories containing all of them
    #     verbatim, weighted 2x, since the English parser splits such tokens
    #     into fragments that match everywhere.
    #   all_terms — otherwise, or if no memory contains the identifiers:
    #     memories matching every query term (stemmed, stop words dropped)
    #     that are also in the vector top 10, so it re-ranks, never adds.
    # Measured on 48 paraphrase + 53 identifier queries: paraphrase back to
    # vector-only quality, identifier R@10 0.65 -> 1.00.
    idents = _ident_tokens(query)
    ident_where = "WHERE " + " AND ".join(conditions + [f"content ILIKE ALL(${param_idx}::text[])"])
    params.append([_ilike_pattern(t) for t in idents])
    # all_terms hits must also be in the vector top ALL_TERMS_GATE: long
    # memories match every term by sheer size, and nomic ranks them near
    # many queries, so an 8 KB memory at vector rank 26 took the top spot.
    # Gate 10 measured best for both models (5 hurt OpenAI identifiers,
    # 20 and 40 still let long memories through under nomic).
    keyword_where = "WHERE " + " AND ".join(
        conditions + [
            "to_tsvector('english', content) @@ (SELECT q FROM kw_query)",
            f"id IN (SELECT id FROM vec WHERE rank <= {ALL_TERMS_GATE})",
        ]
    )
    # Once the planner answers the vec CTE from the HNSW index, the tag and
    # source filters run after the index scan, which stops at about
    # hnsw.ef_search (default 40) rows. A selective filter then leaves fewer
    # than `limit` results, and with no filter the list is capped at 40 while
    # `candidates` asks for up to 200. Iterative scan (pgvector >= 0.8) keeps
    # the index returning rows, in distance order, until the LIMIT is met.
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        rows = await conn.fetch(
            f"""
            WITH kw_query AS (
                SELECT plainto_tsquery('english', $3) AS q
            ),
            vec AS (
                SELECT id, ROW_NUMBER() OVER (ORDER BY embedding <=> $1::vector) AS rank
                FROM memories
                {where_clause}
                ORDER BY embedding <=> $1::vector
                LIMIT $4
            ),
            kw_ident AS (
                SELECT id, ts_rank_cd(to_tsvector('english', content), (SELECT q FROM kw_query), 1) AS fts_score,
                       ROW_NUMBER() OVER (
                           ORDER BY ts_rank_cd(to_tsvector('english', content), (SELECT q FROM kw_query), 1) DESC,
                                    embedding <=> $1::vector
                       ) AS rank
                FROM memories
                {ident_where} AND cardinality(${param_idx}::text[]) > 0
                ORDER BY rank
                LIMIT $4
            ),
            kw_all AS (
                SELECT id, ts_rank_cd(to_tsvector('english', content), (SELECT q FROM kw_query), 1) AS fts_score,
                       ROW_NUMBER() OVER (
                           ORDER BY ts_rank_cd(to_tsvector('english', content), (SELECT q FROM kw_query), 1) DESC,
                                    embedding <=> $1::vector
                       ) AS rank
                FROM memories
                {keyword_where}
                ORDER BY rank
                LIMIT $4
            ),
            kw AS (
                SELECT id, fts_score, rank, 2.0 AS weight, 'identifier' AS mode FROM kw_ident
                UNION ALL
                SELECT id, fts_score, rank, 1.0, 'all_terms' FROM kw_all
                WHERE NOT EXISTS (SELECT 1 FROM kw_ident)
            ),
            fused AS (
                SELECT COALESCE(vec.id, kw.id) AS id,
                       vec.rank AS vector_rank,
                       kw.rank AS keyword_rank,
                       kw.mode AS keyword_mode,
                       COALESCE(kw.fts_score, 0) AS fts_score,
                       COALESCE(1.0 / ({RRF_K} + vec.rank), 0)
                         + COALESCE(kw.weight / ({RRF_K} + kw.rank), 0) AS score
                FROM vec FULL OUTER JOIN kw ON vec.id = kw.id
            )
            SELECT m.id, m.content, m.source, m.tags, m.metadata, m.created_at,
                   1 - (m.embedding <=> $1::vector) AS vector_score,
                   f.keyword_mode
            FROM fused f JOIN memories m ON m.id = f.id
            ORDER BY f.score DESC, vector_score DESC
            LIMIT $2
            """,
            *params,
        )

    results = [_search_result(row) for row in rows]
    reply = {"query": query, "count": len(results), "results": results}
    if results and WEAK_MATCH_THRESHOLD > 0:
        exact = any(r.get("keyword_mode") == "identifier" for r in results)
        if not exact and max(r["similarity"] for r in results) < WEAK_MATCH_THRESHOLD:
            reply["weak_match"] = True
    return json.dumps(reply, cls=MemoryEncoder)


QUERY_PREVIEW_CHARS = 300


def _parse_when(name: str, value: str | None) -> datetime | None:
    """An ISO 8601 date or datetime. Without an offset it is read as UTC."""
    if value is None:
        return None
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(f"{name} must be an ISO 8601 date or datetime, like 2026-01-31") from None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


@mcp.tool()
async def query_memory(
    text: str | None = None,
    tags: TagList = None,
    source: str | None = None,
    memory_type: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    order: str = "newest",
    limit: int = 20,
    offset: int = 0,
    full: bool = False,
) -> str:
    """
    List memories by exact filters, with a total count. Use it for "all X
    since a date", "how many mention Y" or paging through everything that
    matches. Use search_memory to find memories by meaning. All filters are
    optional and combine with AND.

    Args:
        text: Every word must appear in the memory, in any order. Ignores case
              and matches parts of words.
        tags: Only memories with ALL of these tags.
        source: Only memories from this source.
        memory_type: observation, task, decision, idea, reference, person_note
                     or meeting. Memories stored without a type never match.
        created_after: ISO date or datetime, inclusive. UTC unless it has an offset.
        created_before: ISO date or datetime, exclusive. UTC unless it has an offset.
        order: 'newest' (default) or 'oldest', by creation time.
        limit: Maximum number of results (default 20, max 100).
        offset: Number of matches to skip, for paging.
        full: Return whole memories instead of the first 300 characters.

    Returns:
        total (every match, not just this page), count, and results. A result
        cut to its first 300 characters has truncated: true.
    """
    if order not in ("newest", "oldest"):
        raise ToolError("order must be 'newest' or 'oldest'")
    if memory_type is not None:
        memory_type = memory_type.strip().lower()
        if memory_type not in MEMORY_TYPES:
            raise ToolError(f"memory_type must be one of: {', '.join(MEMORY_TYPES)}")
    after = _parse_when("created_after", created_after)
    before = _parse_when("created_before", created_before)
    limit, offset = max(1, min(limit, 100)), max(0, offset)

    conditions, params = [], []
    for clause, value in (
        ("content ILIKE ALL(${}::text[])", [_ilike_pattern(w) for w in (text or "").split()]),
        ("tags @> ${}::text[]", [t.lower().strip() for t in tags or []]),
        ("source = ${}", source),
        ("metadata->'ai'->>'type' = ${}", memory_type),
        ("created_at >= ${}", after),
        ("created_at < ${}", before),
    ):
        if value:
            params.append(value)
            conditions.append(clause.format(len(params)))
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    direction = "DESC" if order == "newest" else "ASC"

    db = await get_pool()
    # One snapshot, so the total and the page agree.
    async with db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        total = await conn.fetchval(f"SELECT count(*) FROM memories {where}", *params)
        rows = await conn.fetch(
            f"""
            SELECT id, content, source, tags, metadata, created_at
            FROM memories {where}
            ORDER BY created_at {direction}, id
            LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
            """,
            *params, limit, offset,
        )

    results = [_memory_result(row) for row in rows]
    if not full:
        for r in results:
            if len(r["content"]) > QUERY_PREVIEW_CHARS:
                r["content"] = r["content"][:QUERY_PREVIEW_CHARS]
                r["truncated"] = True
    return json.dumps({"total": total, "count": len(results), "offset": offset, "results": results}, cls=MemoryEncoder)


def _uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ToolError(f"not a memory id: {value!r} (use the full UUID)") from None


@mcp.tool()
async def get_memory(memory_ids: StrList) -> str:
    """
    Read whole memories by id, for example after query_memory cut them short.

    Args:
        memory_ids: Full UUIDs, up to 20.

    Returns:
        results in the order asked for, and not_found with any ids that
        don't exist.
    """
    ids = list(dict.fromkeys(_uuid(i) for i in memory_ids))
    if not 1 <= len(ids) <= 20:
        raise ToolError("give between 1 and 20 memory ids")
    db = await get_pool()
    rows = await db.fetch(
        "SELECT id, content, source, tags, metadata, created_at, updated_at "
        "FROM memories WHERE id = ANY($1::uuid[])", ids,
    )
    found = {row["id"]: row for row in rows}
    results = [
        {**_memory_result(found[i]), "updated_at": found[i]["updated_at"].isoformat(timespec="minutes")}
        for i in ids if i in found
    ]
    return json.dumps(
        {"count": len(results), "results": results, "not_found": [i for i in ids if i not in found]},
        cls=MemoryEncoder,
    )


def _changed_fields(before: dict | None, after: dict | None) -> list[str]:
    before, after = before or {}, after or {}
    return sorted(k for k in before.keys() | after.keys()
                  if k not in ("id", "updated_at") and before.get(k) != after.get(k))


@mcp.tool()
async def memory_history(memory_id: str, seq: int | None = None, limit: int = 20) -> str:
    """
    Show how a memory changed over time, including after it was deleted.

    Args:
        memory_id: The full UUID of the memory.
        seq: Return this one event in full, with the memory before and after it.
        limit: Maximum number of events, newest first (default 20, max 100).

    Returns:
        Events with seq (which restore_memory takes), at, op, actor, the fields
        that changed and the first 200 characters of the text. With seq, that
        event's full before and after.
    """
    mid = _uuid(memory_id)
    db = await get_pool()
    if seq is not None:
        row = await db.fetchrow(
            "SELECT seq, at, op, actor, before, after FROM memory_events WHERE memory_id = $1 AND seq = $2", mid, seq)
        if not row:
            return json.dumps({"status": "not_found", "id": memory_id, "seq": seq})
        return json.dumps({
            "id": memory_id, "seq": row["seq"], "at": row["at"], "op": row["op"], "actor": row["actor"],
            "before": json.loads(row["before"]) if row["before"] else None,
            "after": json.loads(row["after"]) if row["after"] else None,
        }, cls=MemoryEncoder)

    total = await db.fetchval("SELECT count(*) FROM memory_events WHERE memory_id = $1", mid)
    rows = await db.fetch(
        "SELECT seq, at, op, actor, before, after FROM memory_events WHERE memory_id = $1 "
        "ORDER BY seq DESC LIMIT $2", mid, max(1, min(limit, 100)))
    events = []
    for row in rows:
        before = json.loads(row["before"]) if row["before"] else None
        after = json.loads(row["after"]) if row["after"] else None
        event = {"seq": row["seq"], "at": row["at"].isoformat(timespec="seconds"), "op": row["op"],
                 "actor": row["actor"], "text": ((after or before).get("content") or "")[:200]}
        if row["op"] not in ("store", "delete"):
            event["changed"] = _changed_fields(before, after)
        events.append(event)
    return json.dumps({"id": memory_id, "total": total, "events": events}, cls=MemoryEncoder)


@mcp.tool()
async def restore_memory(memory_id: str, seq: int) -> str:
    """
    Put a memory back to how it was right after an event, or right before it
    if the event is a delete. A deleted memory comes back under the same id.
    The restore is itself logged, so it can be undone the same way.

    Args:
        memory_id: The full UUID of the memory.
        seq: The event to restore to, from memory_history.

    Returns:
        status restored, no_changes or not_found.
    """
    mid = _uuid(memory_id)
    db = await get_pool()
    event = await db.fetchrow(
        "SELECT op, before, after FROM memory_events WHERE memory_id = $1 AND seq = $2", mid, seq)
    if not event:
        return json.dumps({"status": "not_found", "id": memory_id, "seq": seq})
    old = json.loads(event["before"] if event["op"] == "delete" else event["after"])
    if old.get("content") is None:
        raise ToolError("that event's text was purged, so there is nothing to restore")

    # Embedded before the transaction, so no connection is held meanwhile. The
    # vector isn't in the log, and the model may have changed since.
    embedding, truncated = await get_embedding(old["content"], "doc")
    meta = _embedding_meta(old.get("metadata") or {}, truncated)
    created = datetime.fromisoformat(old["created_at"]) if old.get("created_at") else None

    async with db.acquire() as conn, conn.transaction():
        now = await conn.fetchrow(
            f"SELECT content, source, tags, metadata, {_SNAPSHOT_SQL} AS snap FROM memories WHERE id = $1 FOR UPDATE",
            mid)
        if now and (now["content"], now["source"], now["tags"], json.loads(now["metadata"] or "{}")) == (
                old["content"], old["source"], old["tags"], meta):
            return json.dumps({"status": "no_changes", "id": memory_id})
        row = await conn.fetchrow(
            f"""
            INSERT INTO memories (id, content, embedding, embedding_model, source, tags, metadata, created_at)
            VALUES ($1, $2, $3::vector, $4, $5, $6, $7::jsonb, COALESCE($8, now()))
            ON CONFLICT (id) DO UPDATE SET
                content = EXCLUDED.content, embedding = EXCLUDED.embedding,
                embedding_model = EXCLUDED.embedding_model, source = EXCLUDED.source,
                tags = EXCLUDED.tags, metadata = EXCLUDED.metadata, updated_at = now()
            RETURNING {_SNAPSHOT_SQL} AS snap
            """,
            mid, old["content"], str(embedding), EMBEDDING_MODEL, old["source"], old["tags"], json.dumps(meta), created)
        await _record_event(conn, mid, "restore", now["snap"] if now else None, row["snap"])
    return json.dumps({"status": "restored", "id": memory_id, "seq": seq, "content_preview": old["content"][:200]})


@mcp.tool()
async def list_recent(limit: int = 20, source: str | None = None) -> str:
    """
    List the most recent memories.

    Args:
        limit: Number of memories to return (default 20, max 100).
        source: Optional filter by source.

    Returns:
        List of recent memories in reverse chronological order.
    """
    db = await get_pool()
    limit = min(limit, 100)

    if source:
        rows = await db.fetch(
            "SELECT id, content, source, tags, metadata, created_at FROM memories WHERE source = $1 ORDER BY created_at DESC LIMIT $2",
            source,
            limit,
        )
    else:
        rows = await db.fetch(
            "SELECT id, content, source, tags, metadata, created_at FROM memories ORDER BY created_at DESC LIMIT $1",
            limit,
        )

    results = [
        {
            "id": str(row["id"]),
            "content": row["content"][:200],
            "source": row["source"],
            "tags": row["tags"],
            "created_at": row["created_at"].isoformat(),
        }
        for row in rows
    ]

    return json.dumps(
        {"count": len(results), "results": results}, cls=MemoryEncoder
    )


@mcp.tool()
async def delete_memory(memory_id: str) -> str:
    """
    Delete a specific memory by ID.

    Args:
        memory_id: The UUID of the memory to delete.

    Returns:
        Confirmation of deletion.
    """
    db = await get_pool()
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"DELETE FROM memories WHERE id = $1 RETURNING {_SNAPSHOT_SQL} AS snap",
            memory_id,
        )
        if row:
            await _record_event(conn, memory_id, "delete", row["snap"], None)

    if row:
        return json.dumps({"status": "deleted", "id": memory_id})
    else:
        return json.dumps({"status": "not_found", "id": memory_id})


@mcp.tool()
async def update_memory(
    memory_id: str,
    content: str | None = None,
    tags: TagList = None,
    metadata: MetaDict = None,
    action_items: TagList = None,
    memory_type: str | None = None,
) -> str:
    """
    Update an existing memory. Re-embeds automatically if content changes.

    Args:
        memory_id: The UUID of the memory to update.
        content: New content (triggers re-embedding). Leave empty to keep existing.
        tags: New tags (replaces existing). Leave empty to keep existing.
        metadata: New metadata (merged with existing). Leave empty to keep existing.
        action_items: Replace the memory's action items (same rules as
            store_memory; [] clears them). Resets which items are resolved.
            Leave empty to keep existing.
        memory_type: Replace the memory's type. Leave empty to keep existing.

    Returns:
        Updated memory details, or not_found if the ID doesn't exist.
    """
    if content is not None and (err := _markup_error(content)):
        return json.dumps(err)
    client_ai = _client_ai_metadata(action_items, memory_type)
    if client_ai and client_ai.get("status") == "error":
        return json.dumps(client_ai)

    db = await get_pool()

    # Unlocked read: only to decide whether the new content needs embedding.
    pre = await db.fetchrow("SELECT content FROM memories WHERE id = $1", memory_id)
    if not pre:
        return json.dumps({"status": "not_found", "id": memory_id})

    async def embed() -> tuple:
        if client_ai is not None:
            (embedding, truncated), ai_metadata = await get_embedding(content, "doc"), {}
        else:
            (embedding, truncated), ai_metadata = await asyncio.gather(
                get_embedding(content, "doc"),
                extract_metadata(content),
            )
        return embedding, truncated, ai_metadata

    def payload(r) -> str:
        return json.dumps(
            {
                "status": "updated",
                "id": str(r["id"]),
                "content_preview": r["content"][:200],
                "source": r["source"],
                "tags": r["tags"],
                "metadata": json.loads(r["metadata"]) if r["metadata"] else {},
                "created_at": r["created_at"].isoformat(),
                "updated_at": r["updated_at"].isoformat(),
            },
            cls=MemoryEncoder,
        )

    embedded = None
    if content is not None and content != pre["content"]:
        embedded = await embed()

    # The row lock is taken only after the embedding call, so no connection is
    # held across the request. If another writer changed the content in the
    # meantime and there is no embedding yet, leave the transaction, embed once
    # and lock again.
    for _ in range(2):
        async with db.acquire() as conn, conn.transaction():
            locked = await conn.fetchrow(
                "SELECT id, content, source, tags, metadata, created_at, updated_at, "
                f"{_SNAPSHOT_SQL} AS snap FROM memories WHERE id = $1 FOR UPDATE",
                memory_id,
            )
            if not locked:
                return json.dumps({"status": "not_found", "id": memory_id})

            needs_content = content is not None and content != locked["content"]
            if needs_content and embedded is None:
                pass  # leave the transaction, embed, go round again
            else:
                set_clauses = ["updated_at = NOW()"]
                params: list = [memory_id]  # $1
                idx = 2
                stored_meta = locked["metadata"]

                if needs_content:
                    embedding, truncated, ai_metadata = embedded
                    ai_tags = [t.lower().strip() for t in ai_metadata.pop("topic_tags", [])]

                    # If caller also provided tags, use those + AI tags; otherwise use existing + AI tags
                    if tags is not None:
                        new_tags = list(dict.fromkeys(
                            [t.lower().strip() for t in tags] + ai_tags
                        ))
                    else:
                        new_tags = list(dict.fromkeys(
                            (locked["tags"] or []) + ai_tags
                        ))

                    set_clauses.append(f"content = ${idx}")
                    params.append(content)
                    idx += 1
                    set_clauses.append(f"embedding = ${idx}::vector")
                    params.append(str(embedding))
                    idx += 1
                    set_clauses.append(f"embedding_model = ${idx}")
                    params.append(EMBEDDING_MODEL)
                    idx += 1
                    set_clauses.append(f"tags = ${idx}")
                    params.append(new_tags)
                    idx += 1

                    # Merge AI metadata into existing
                    existing_meta = json.loads(stored_meta) if stored_meta else {}
                    if metadata:
                        existing_meta.update(metadata)
                    if ai_metadata:
                        existing_meta["ai"] = ai_metadata
                    if client_ai is not None:
                        _apply_client_ai(existing_meta, client_ai)
                    _embedding_meta(existing_meta, truncated)
                    set_clauses.append(f"metadata = ${idx}::jsonb")
                    params.append(json.dumps(existing_meta))
                    idx += 1
                else:
                    # No content change: handle tags and metadata independently,
                    # and only write a column whose value differs.
                    if tags is not None:
                        new_tags = [t.lower().strip() for t in tags]
                        if new_tags != locked["tags"]:
                            set_clauses.append(f"tags = ${idx}")
                            params.append(new_tags)
                            idx += 1

                    if metadata is not None or client_ai is not None:
                        existing_meta = json.loads(stored_meta) if stored_meta else {}
                        existing_meta.update(metadata or {})
                        if client_ai is not None:
                            _apply_client_ai(existing_meta, client_ai)
                        if stored_meta is None or existing_meta != json.loads(stored_meta):
                            set_clauses.append(f"metadata = ${idx}::jsonb")
                            params.append(json.dumps(existing_meta))
                            idx += 1

                if not needs_content and tags is None and metadata is None and client_ai is None:
                    return json.dumps({"status": "no_changes", "id": memory_id})

                if len(set_clauses) == 1:
                    # Values equal to the stored ones: no write and no event.
                    return payload(locked)

                row = await conn.fetchrow(
                    f"UPDATE memories SET {', '.join(set_clauses)} WHERE id = $1 "
                    f"RETURNING id, content, source, tags, metadata, created_at, updated_at, {_SNAPSHOT_SQL} AS snap",
                    *params,
                )
                await _record_event(conn, row["id"], "update", locked["snap"], row["snap"])
                return payload(row)
        embedded = await embed()
    raise RuntimeError("update_memory: content changed again while embedding")


def _action_item_state(action_items: list, resolved: list[int], resolutions: dict) -> dict:
    """Open/resolved split for tool responses; resolved items carry their note."""
    resolved_set = set(resolved)
    return {
        "open": [{"index": i, "text": t} for i, t in enumerate(action_items) if i not in resolved_set],
        "resolved": [
            {"index": i, "text": action_items[i], **resolutions.get(str(i), {})}
            for i in resolved if i < len(action_items)
        ],
    }


@mcp.tool()
async def resolve_action_items(
    memory_id: str,
    indices: IntList,
    reason: str | None = None,
    evidence_id: str | None = None,
) -> str:
    """
    Mark action items on a memory as resolved (done / no longer open).

    Resolution state is stored in metadata.ai.resolved_indices as a list of
    integer indices into the memory's action_items array. Indices are 0-based.
    Call at end of a session when you have completed work matching a prior TODO
    surfaced by weekly_review.

    Args:
        memory_id: UUID of the memory whose action items to resolve.
        indices: 0-based indices into metadata.ai.action_items to mark resolved.
        reason: Optional short note on why (e.g. "done: shipped in PR #12",
                "superseded: decided against"). Stored per index in
                metadata.ai.resolutions so the closure can be audited later.
        evidence_id: Optional UUID of a memory that shows the item was done.

    Returns:
        Updated open/resolved state for that memory, plus any invalid indices ignored.
    """
    db = await get_pool()
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"SELECT id, metadata, {_SNAPSHOT_SQL} AS snap FROM memories WHERE id = $1 FOR UPDATE",
            memory_id,
        )
        if not row:
            return json.dumps({"status": "not_found", "id": memory_id})

        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        stored_meta = json.loads(row["metadata"]) if row["metadata"] else {}
        ai = meta.get("ai") or {}
        action_items = ai.get("action_items") or []

        if not action_items:
            return json.dumps({
                "status": "no_action_items",
                "id": memory_id,
            })

        existing_resolved = set(ai.get("resolved_indices") or [])
        valid_new = {i for i in indices if 0 <= i < len(action_items)}
        invalid = sorted({i for i in indices if not (0 <= i < len(action_items))})
        merged = sorted(existing_resolved | valid_new)

        if merged != (ai.get("resolved_indices") or []):
            ai["resolved_indices"] = merged
        # Only a call that resolves a valid index records a note, so a call
        # with only invalid indices leaves metadata untouched.
        if (reason or evidence_id) and valid_new:
            resolutions = ai.get("resolutions") or {}
            note = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if reason:
                note["reason"] = reason
            if evidence_id:
                note["evidence_id"] = evidence_id
            for i in valid_new:
                resolutions[str(i)] = note
            ai["resolutions"] = resolutions
        meta["ai"] = ai

        # A call that changes nothing writes nothing and logs nothing.
        if meta != stored_meta:
            updated = await conn.fetchrow(
                "UPDATE memories SET metadata = $2::jsonb, updated_at = NOW() WHERE id = $1 "
                f"RETURNING {_SNAPSHOT_SQL} AS snap",
                memory_id,
                json.dumps(meta),
            )
            await _record_event(conn, memory_id, "resolve", row["snap"], updated["snap"])

    return json.dumps({
        "status": "updated",
        "id": memory_id,
        **_action_item_state(action_items, merged, ai.get("resolutions") or {}),
        "invalid_indices": invalid,
    })


@mcp.tool()
async def unresolve_action_items(memory_id: str, indices: IntList) -> str:
    """
    Reverse resolve_action_items — remove indices from metadata.ai.resolved_indices.

    Args:
        memory_id: UUID of the memory.
        indices: 0-based indices to remove from the resolved list.

    Returns:
        Updated open/resolved state for that memory.
    """
    db = await get_pool()
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            f"SELECT id, metadata, {_SNAPSHOT_SQL} AS snap FROM memories WHERE id = $1 FOR UPDATE",
            memory_id,
        )
        if not row:
            return json.dumps({"status": "not_found", "id": memory_id})

        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        stored_meta = json.loads(row["metadata"]) if row["metadata"] else {}
        had_ai = "ai" in meta
        ai = meta.get("ai") or {}
        action_items = ai.get("action_items") or []

        existing_resolved = set(ai.get("resolved_indices") or [])
        merged = sorted(existing_resolved - set(indices))

        if merged != (ai.get("resolved_indices") or []):
            ai["resolved_indices"] = merged
        resolutions = ai.get("resolutions") or {}
        removed = [resolutions.pop(str(i), None) for i in indices]
        # Touch the key only when a note was removed, so a call that clears
        # nothing leaves the stored metadata exactly as it was.
        if any(r is not None for r in removed):
            if resolutions:
                ai["resolutions"] = resolutions
            else:
                ai.pop("resolutions", None)
        if ai or had_ai:
            meta["ai"] = ai

        # A call that changes nothing writes nothing and logs nothing.
        if meta != stored_meta:
            updated = await conn.fetchrow(
                "UPDATE memories SET metadata = $2::jsonb, updated_at = NOW() WHERE id = $1 "
                f"RETURNING {_SNAPSHOT_SQL} AS snap",
                memory_id,
                json.dumps(meta),
            )
            await _record_event(conn, memory_id, "unresolve", row["snap"], updated["snap"])

    return json.dumps({
        "status": "updated",
        "id": memory_id,
        **_action_item_state(action_items, merged, resolutions),
    })


@mcp.tool()
async def weekly_review(
    days: int = 7,
    include_memories: bool = False,
    memory_limit: int = 50,
    include_resolved: bool = False,
) -> str:
    """
    Review memories from the last N days: daily counts, type/tag distribution, and action items.

    Action items are returned as structured dicts ({memory_id, index, date, text})
    so they can be passed directly to resolve_action_items. By default only
    unresolved items are returned.

    Args:
        days: Number of days to look back (default 7).
        include_memories: If True, include a per-memory list grouped by date (truncated).
                          Default False — the digest alone is usually enough and keeps output small.
        memory_limit: When include_memories=True, cap total memories returned (default 50,
                      most recent first). Use list_recent for fuller pagination.
        include_resolved: If True, also include already-resolved action items (flagged
                          resolved: true). Default False.

    Returns:
        Compact digest for the LLM to synthesize themes and insights.
    """
    db = await get_pool()
    since = datetime.now(timezone.utc) - timedelta(days=days)

    rows = await db.fetch(
        """
        SELECT id, content, source, tags, metadata, created_at
        FROM memories
        WHERE created_at >= $1
        ORDER BY created_at DESC
        """,
        since,
    )

    daily_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    tag_counts: dict[str, int] = {}
    open_action_items: list[dict] = []
    resolved_action_items: list[dict] = []

    for row in rows:
        date_key = row["created_at"].strftime("%Y-%m-%d")
        daily_counts[date_key] = daily_counts.get(date_key, 0) + 1

        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        ai = meta.get("ai", {})

        mem_type = ai.get("type", "unknown")
        type_counts[mem_type] = type_counts.get(mem_type, 0) + 1

        for tag in row["tags"] or []:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1

        items = ai.get("action_items") or []
        resolved_indices = set(ai.get("resolved_indices") or [])
        mem_id = str(row["id"])
        for idx, text in enumerate(items):
            record = {
                "memory_id": mem_id,
                "index": idx,
                "date": date_key,
                "text": text,
            }
            if idx in resolved_indices:
                record["resolved"] = True
                record.update((ai.get("resolutions") or {}).get(str(idx), {}))
                resolved_action_items.append(record)
            else:
                open_action_items.append(record)

    displayed = open_action_items + resolved_action_items if include_resolved else open_action_items

    ACTION_ITEM_CAP = 50
    action_items_truncated = len(displayed) > ACTION_ITEM_CAP

    result: dict = {
        "period": f"Last {days} days",
        "total_memories": len(rows),
        "daily_counts": dict(sorted(daily_counts.items(), reverse=True)),
        "type_distribution": type_counts,
        "tag_distribution": dict(
            sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:20]
        ),
        "action_items": displayed[:ACTION_ITEM_CAP],
        "action_items_truncated": action_items_truncated,
        "action_items_total": len(displayed),
        "open_action_items_count": len(open_action_items),
        "resolved_action_items_count": len(resolved_action_items),
    }

    if include_memories:
        by_date: dict[str, list] = {}
        for row in rows[:memory_limit]:
            date_key = row["created_at"].strftime("%Y-%m-%d")
            meta = json.loads(row["metadata"]) if row["metadata"] else {}
            ai = meta.get("ai", {})
            by_date.setdefault(date_key, []).append({
                "id": str(row["id"]),
                "content": row["content"][:100],
                "source": row["source"],
                "tags": row["tags"],
                "type": ai.get("type", "unknown"),
            })
        result["by_date"] = by_date
        result["memories_returned"] = min(memory_limit, len(rows))
        result["memories_truncated"] = len(rows) > memory_limit

    return json.dumps(result, cls=MemoryEncoder)


OPEN_ITEMS_DEFAULT_LIMIT, OPEN_ITEMS_MAX_LIMIT = 50, 200
# The resolved list is a recent-activity view, so it has its own small cap.
# The reply is built with ensure_ascii=False, so the largest reply (200 open + 15
# resolved, items at the 300 char cap) stays under the ~100k char client cap.
OPEN_ITEMS_RESOLVED_MAX = 15


def _resolution_time(note: object, updated_at: datetime) -> tuple[datetime, bool]:
    """When an item was resolved, and whether that time is approximate.

    A resolution note carries its own time. An item resolved without a note
    has none, so the memory's updated_at stands in for it.
    """
    at = note.get("at") if isinstance(note, dict) else None
    if isinstance(at, str):
        try:
            when = datetime.fromisoformat(at)
            return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)), False
        except ValueError:
            pass
    return updated_at, True


@mcp.tool()
async def open_action_items(
    limit: int = OPEN_ITEMS_DEFAULT_LIMIT,
    tags: TagList = None,
    source: str | None = None,
    order: str = "oldest",
    include_resolved: bool = False,
    resolved_days: int = 7,
) -> str:
    """
    List unresolved action items of any age. weekly_review only covers memories
    created inside its window; this covers the whole store.

    Items are returned as {memory_id, index, date, text}, ready to pass to
    resolve_action_items. date is the day the memory was created.

    Args:
        limit: Maximum items to return (default 50, max 200). Counts items, not memories.
        tags: Optional tag filter. Only memories with ALL of these tags.
        source: Optional source filter (e.g. 'claude-code').
        order: 'oldest' (default) or 'newest', by the memory's creation time.
        include_resolved: If True, also return items resolved in the last
                          resolved_days days, in a separate 'resolved' list.
        resolved_days: Window for include_resolved (default 7, max 36500).
                       The resolved list is capped at min(limit, 15) items.

    Returns:
        items, count, total_open and truncated. With include_resolved, also
        resolved (most recent first), each with 'at' and any reason or
        evidence_id. An item resolved without a note has no recorded time, so
        'at' is the memory's last update and the item carries approximate: true.
    """
    order = (order or "oldest").strip().lower()
    if order not in ("oldest", "newest"):
        return json.dumps({"status": "error", "error": "order must be 'oldest' or 'newest'"})
    limit = max(1, min(limit, OPEN_ITEMS_MAX_LIMIT))
    resolved_days = max(1, min(resolved_days, 36500))
    resolved_limit = min(limit, OPEN_ITEMS_RESOLVED_MAX)

    conditions = [
        "CASE WHEN jsonb_typeof(metadata->'ai'->'action_items') = 'array' "
        "THEN jsonb_array_length(metadata->'ai'->'action_items') > 0 "
        "ELSE false END"
    ]
    params: list = []
    if tags:
        params.append([t.lower().strip() for t in tags])
        conditions.append(f"tags @> ${len(params)}::text[]")
    if source:
        params.append(source)
        conditions.append(f"source = ${len(params)}")
    direction = {"oldest": "ASC", "newest": "DESC"}[order]

    db = await get_pool()
    rows = await db.fetch(
        f"""
        SELECT id, metadata, created_at, updated_at
        FROM memories
        WHERE {' AND '.join(conditions)}
        ORDER BY created_at {direction}, id {direction}
        """,
        *params,
    )

    cutoff = datetime.now(timezone.utc) - timedelta(days=resolved_days)
    open_list: list[dict] = []
    resolved_list: list[tuple[datetime, dict]] = []

    for row in rows:
        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        ai = meta.get("ai") if isinstance(meta, dict) else None
        if not isinstance(ai, dict):
            continue
        items = ai.get("action_items")
        if not isinstance(items, list):
            continue
        raw_resolved = ai.get("resolved_indices")
        resolved_set = (
            {i for i in raw_resolved if isinstance(i, int)}
            if isinstance(raw_resolved, list) else set()
        )
        resolutions = ai.get("resolutions")
        if not isinstance(resolutions, dict):
            resolutions = {}
        date = row["created_at"].strftime("%Y-%m-%d")
        for idx, text in enumerate(items):
            record = {"memory_id": str(row["id"]), "index": idx, "date": date, "text": text}
            if idx not in resolved_set:
                open_list.append(record)
            elif include_resolved:
                note = resolutions.get(str(idx))
                when, approx = _resolution_time(note, row["updated_at"])
                if when < cutoff:
                    continue
                record["resolved"] = True
                if isinstance(note, dict):
                    record.update(note)
                if approx:
                    record["at"] = row["updated_at"].isoformat(timespec="seconds")
                    record["approximate"] = True
                resolved_list.append((when, record))

    result: dict = {
        "items": open_list[:limit],
        "count": min(len(open_list), limit),
        "total_open": len(open_list),
        "truncated": len(open_list) > limit,
        "order": order,
    }
    if include_resolved:
        resolved_list.sort(key=lambda p: p[0], reverse=True)
        result.update({
            "resolved": [r for _, r in resolved_list[:resolved_limit]],
            "resolved_count": min(len(resolved_list), resolved_limit),
            "total_resolved": len(resolved_list),
            "resolved_truncated": len(resolved_list) > resolved_limit,
            "resolved_days": resolved_days,
        })
    return json.dumps(result, cls=MemoryEncoder, ensure_ascii=False)


@mcp.tool()
async def memory_stats() -> str:
    """
    Aggregate statistics: total count, source distribution, top tags, and daily activity.

    Returns:
        Dashboard-style stats about your memory store.
    """
    db = await get_pool()

    total = await db.fetchval("SELECT COUNT(*) FROM memories")

    source_rows = await db.fetch(
        "SELECT source, COUNT(*) as cnt FROM memories GROUP BY source ORDER BY cnt DESC"
    )
    sources = {row["source"]: row["cnt"] for row in source_rows}

    tag_rows = await db.fetch(
        """
        SELECT tag, COUNT(*) as cnt
        FROM memories, unnest(tags) AS tag
        GROUP BY tag
        ORDER BY cnt DESC
        LIMIT 20
        """
    )
    top_tags = {row["tag"]: row["cnt"] for row in tag_rows}

    activity_rows = await db.fetch(
        """
        SELECT DATE(created_at) as day, COUNT(*) as cnt
        FROM memories
        WHERE created_at >= NOW() - INTERVAL '30 days'
        GROUP BY day
        ORDER BY day DESC
        """
    )
    daily_activity = {row["day"].isoformat(): row["cnt"] for row in activity_rows}

    return json.dumps(
        {
            "total_memories": total,
            "sources": sources,
            "top_tags": top_tags,
            "daily_activity_30d": daily_activity,
        }
    )


@mcp.tool()
async def find_related(
    threshold: float | None = None,
    tags: TagList = None,
    limit: int = 50,
) -> str:
    """
    Find clusters of related memories that may be candidates for consolidation.

    Args:
        threshold: Minimum cosine similarity to consider related (range 0.7-0.99).
                   Defaults to the server's FIND_RELATED_THRESHOLD, which is
                   tuned per embedding model; omit it unless you need to widen or narrow.
        tags: Optional tag filter — only consider memories with ALL of these tags.
        limit: Maximum number of pairs to analyze (default 50).

    Returns:
        Clusters of related memories with similarity scores and content previews.
        Use update_memory to merge and delete_memory to remove redundant entries.
    """
    db = await get_pool()
    if threshold is None:
        threshold = FIND_RELATED_THRESHOLD
    threshold = max(0.7, min(0.99, threshold))
    limit = min(limit, 200)

    tag_filter_m1 = tag_filter_m2 = ""
    params: list = [threshold, limit, FIND_RELATED_NEIGHBORS + 1]  # +1: each row finds itself
    if tags:
        params.append([t.lower().strip() for t in tags])
        tag_filter_m1 = "AND m1.tags @> $4::text[]"
        tag_filter_m2 = "WHERE m2.tags @> $4::text[]"

    # Per-row k-NN through the HNSW index, then dedupe a→b / b→a into pairs.
    # The planner prices a seq scan (or, with tags, a GIN bitmap scan) + sort per
    # row below the HNSW scan, which is O(n²) again and slower than the old
    # self-join, so both are disabled for this transaction. Iterative scan keeps
    # the index returning rows when the tag filter discards the nearest ones.
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL enable_seqscan = off")
        await conn.execute("SET LOCAL enable_bitmapscan = off")
        await conn.execute("SET LOCAL jit = off")
        await conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        await conn.execute(f"SET LOCAL hnsw.ef_search = {max(40, FIND_RELATED_NEIGHBORS + 1)}")
        rows = await conn.fetch(
            f"""
            WITH edges AS (
                SELECT LEAST(m1.id, nb.id) AS id_a, GREATEST(m1.id, nb.id) AS id_b, nb.similarity
                FROM memories m1
                CROSS JOIN LATERAL (
                    SELECT m2.id, 1 - (m1.embedding <=> m2.embedding) AS similarity
                    FROM memories m2
                    {tag_filter_m2}
                    ORDER BY m1.embedding <=> m2.embedding
                    LIMIT $3
                ) nb
                WHERE m1.embedding IS NOT NULL {tag_filter_m1}
                  AND nb.id <> m1.id AND nb.similarity >= $1
            ),
            pairs AS (
                SELECT id_a, id_b, MAX(similarity) AS similarity
                FROM edges
                GROUP BY id_a, id_b
                ORDER BY similarity DESC
                LIMIT $2
            )
            SELECT
                a.id AS id_a, a.content AS content_a, a.tags AS tags_a, a.created_at AS created_a,
                b.id AS id_b, b.content AS content_b, b.tags AS tags_b, b.created_at AS created_b,
                p.similarity
            FROM pairs p
            JOIN memories a ON a.id = p.id_a
            JOIN memories b ON b.id = p.id_b
            ORDER BY p.similarity DESC
            """,
            *params,
        )

    if not rows:
        return json.dumps({"threshold": threshold, "clusters": [], "total_clusters": 0, "total_memories_in_clusters": 0})

    # Union-find clustering
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    # Collect memory details and pairs
    memory_details: dict[str, dict] = {}
    pair_list: list[dict] = []

    for row in rows:
        id_a, id_b = str(row["id_a"]), str(row["id_b"])
        union(id_a, id_b)
        pair_list.append({"id_a": id_a, "id_b": id_b, "similarity": round(float(row["similarity"]), 4)})

        if id_a not in memory_details:
            memory_details[id_a] = {
                "id": id_a, "content_preview": row["content_a"][:200],
                "tags": row["tags_a"], "created_at": row["created_a"].isoformat(),
            }
        if id_b not in memory_details:
            memory_details[id_b] = {
                "id": id_b, "content_preview": row["content_b"][:200],
                "tags": row["tags_b"], "created_at": row["created_b"].isoformat(),
            }

    # Group by cluster root
    clusters_map: dict[str, list[str]] = {}
    for mem_id in memory_details:
        root = find(mem_id)
        clusters_map.setdefault(root, []).append(mem_id)

    # Build output, sorted by cluster size descending
    clusters = []
    for members in sorted(clusters_map.values(), key=len, reverse=True):
        if len(members) < 2:
            continue
        cluster_pairs = [p for p in pair_list if p["id_a"] in members and p["id_b"] in members]
        clusters.append({
            "size": len(members),
            "memories": [memory_details[m] for m in sorted(members, key=lambda m: memory_details[m]["created_at"])],
            "pairs": sorted(cluster_pairs, key=lambda p: p["similarity"], reverse=True),
        })

    return json.dumps(
        {
            "threshold": threshold,
            "clusters": clusters,
            "total_clusters": len(clusters),
            "total_memories_in_clusters": sum(c["size"] for c in clusters),
        },
        cls=MemoryEncoder,
    )


# ─── Health Check ─────────────────────────────────────────────────────────


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    """Liveness + DB-connectivity probe. Exempt from auth (see middleware).

    Also reports whether a local (Ollama) embedder is reachable. That is
    informational only: a down embedder breaks stores and searches but not
    reads, and failing the probe would restart-loop the container for nothing.
    """
    try:
        db = await get_pool()
        await db.fetchval("SELECT 1")
    except Exception as e:
        logger.warning("Health check failed: %s", e)
        return JSONResponse({"status": "unhealthy", "error": str(e)}, status_code=503)

    body = {"status": "ok", "embedding_model": EMBEDDING_MODEL}
    if EMBEDDING_PROVIDER == "ollama":
        # Ollama's root answers "Ollama is running"; no model load, no CPU cost.
        base = EMBEDDING_API_URL.split("/api/")[0]
        try:
            r = await get_http_client().get(base, timeout=3.0)
            body["embedder"] = "ok" if r.status_code == 200 else f"http {r.status_code}"
        except Exception as e:
            body["embedder"] = f"unreachable: {type(e).__name__}"
    return JSONResponse(body)


# ─── Webhook Endpoint ───────────────────────────────────────────────────


@mcp.custom_route("/webhook/capture", methods=["POST"])
async def capture_webhook(request: Request) -> JSONResponse:
    """REST endpoint for external capture sources (web form, scripts, etc.).

    Auth is handled by the Starlette BearerAuthMiddleware.
    """
    allowed = _allowed_tools()
    if allowed is not None and "store_memory" not in allowed:
        return JSONResponse({"error": "This key may not store memories"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    content = body.get("content")
    if not content or not isinstance(content, str):
        return JSONResponse(
            {"error": "Missing or invalid 'content' field"}, status_code=400
        )

    result = await _store_memory_impl(
        content=content,
        source=body.get("source", "webhook"),
        tags=body.get("tags"),
        metadata=body.get("metadata"),
        action_items=body.get("action_items"),
        memory_type=body.get("memory_type"),
    )
    return JSONResponse(result, status_code=400 if result.get("status") == "error" else 200)


# ─── Prompts ─────────────────────────────────────────────────────────────


@mcp.prompt()
def memory_migration() -> str:
    """Instructs the LLM to extract and store every meaningful piece of information from the current conversation."""
    return (
        "Review the entire conversation above. Extract every meaningful piece of information, including:\n"
        "- User preferences and decisions\n"
        "- Technical details and configurations\n"
        "- Action items and commitments\n"
        "- People mentioned and their roles/context\n"
        "- Key facts, observations, and insights\n\n"
        "For EACH piece of information, call `store_memory` with:\n"
        "- `content`: A self-contained description (should make sense without conversation context)\n"
        "- `source`: 'conversation-migration'\n"
        "- `tags`: Relevant categorical tags\n"
        "- `metadata`: Any structured data (e.g. project name, priority, person's role)\n\n"
        "Store each item as a separate memory. Prefer more granular memories over fewer large ones.\n"
        "Do not store trivial small talk or tool output — focus on durable, reusable knowledge."
    )


@mcp.prompt()
def quick_capture(text: str, context: str = "") -> str:
    """Takes raw text and optional context, instructs the LLM to store an optimally-phrased memory."""
    prompt = (
        f"The user wants to capture this as a memory:\n\n"
        f"Text: {text}\n"
    )
    if context:
        prompt += f"Context: {context}\n"
    prompt += (
        "\nDetermine the optimal:\n"
        "- `content`: Rewrite the text to be self-contained, clear, and searchable\n"
        "- `source`: Best source label for this type of information\n"
        "- `tags`: 2-4 relevant tags\n"
        "- `metadata`: Any structured fields worth extracting\n\n"
        "Then call `store_memory` with these values. Return the result to the user."
    )
    return prompt


# ─── Key Policy Check ────────────────────────────────────────────────────
# Runs once all tools are registered: a misspelt tool name would otherwise
# leave a key with fewer tools than its log line claims.

_registered_tools = {t.name for t in asyncio.run(mcp.list_tools())}
for _source, _tools in KEY_TOOL_POLICY.items():
    _unknown = _tools - _registered_tools
    if _unknown:
        raise RuntimeError(
            f"MCP_KEY_TOOLS_{_source.upper()} names unknown tools: {sorted(_unknown)}"
        )


# ─── Entry Point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    asyncio.run(check_embedding_config())
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=8000,
        middleware=[StarletteMiddleware(BearerAuthMiddleware)],
    )
