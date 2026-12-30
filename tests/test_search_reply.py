"""Check what a search_memory reply carries and leaves out.

Starts a throwaway pgvector container with three rows and calls the server's
own search_memory with a stubbed embedding. No network or paid API is used.

Run (needs Docker, asyncpg and the server's requirements):

    python tests/test_search_reply.py

Exit code 0 on pass, 1 on any failed check.
"""
import asyncio
import json
import os
import subprocess
import sys

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_search_iterative_scan import DIMS, REPO, check, failures, load_server, start_db  # noqa: E402

BASE = {"id", "content", "source", "tags", "similarity", "created_at"}


def vec(cos):
    """A unit vector at the given cosine to the query vector (1, 0, 0, ...)."""
    return [cos, (1 - cos * cos) ** 0.5] + [0.0] * (DIMS - 2)


ROWS = [
    ("plain note", 0.90, None),
    ("note about web-01.example", 0.80, {
        "company": "Example",
        "embedding": {"truncated": True},
        "ai": {"type": "task", "extracted_by": "client", "entities": {"people": ["Ann"]},
               "action_items": ["done thing", "open thing"], "resolved_indices": [0],
               "resolutions": {"0": {"reason": "long closing note"}}}}),
    ("all items closed", 0.70, {"ai": {"action_items": ["x"], "resolved_indices": [0]}}),
]


async def run(url, mod, fn):
    pool = await asyncpg.create_pool(url, min_size=1, max_size=1)
    try:
        schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({DIMS})")
        async with pool.acquire() as c:
            await c.execute(schema)
            for content, cos, meta in ROWS:
                await c.execute(
                    "INSERT INTO memories (content, embedding, source, metadata) VALUES ($1, $2::vector, 't', $3::jsonb)",
                    content, str(vec(cos)), json.dumps(meta or {}))

        async def fake_embedding(text, *a, **k):
            return vec(1.0), False

        async def fake_pool():
            return pool

        mod.get_embedding, mod.get_pool = fake_embedding, fake_pool

        async def search(query, threshold=0.0):
            mod.WEAK_MATCH_THRESHOLD = threshold
            return json.loads(await fn(query))

        reply = await search("zzqx")
        plain, task, closed = reply["results"]
        check(set(plain) == BASE, "plain result has only the base keys")
        check(set(task) == BASE | {"memory_type", "open_action_items", "metadata"}, "task result adds its extras")
        check(task["memory_type"] == "task", "memory_type comes from metadata.ai")
        check(task["open_action_items"] == [{"index": 1, "text": "open thing"}],
              "only the open item is listed, with its original index")
        check(task["metadata"] == {"company": "Example"}, "user metadata is kept, ai and embedding are not")
        check("long closing note" not in json.dumps(reply), "resolution notes are left out")
        check(set(closed) == BASE, "a memory with every item resolved shows none")

        check("weak_match" not in reply, "threshold 0 never flags")
        check((await search("zzqx", 0.95)).get("weak_match") is True, "best match under the threshold is flagged")
        check("weak_match" not in await search("zzqx", 0.85), "best match over the threshold is not flagged")
        ident = await search("web-01.example", 0.95)
        check(any(r.get("keyword_mode") == "identifier" for r in ident["results"]), "identifier query matched exactly")
        check("weak_match" not in ident, "an identifier match is never weak")
    finally:
        await pool.close()


if __name__ == "__main__":
    name, url = start_db()
    try:
        # Import before the event loop starts: the server runs its own at import.
        mod, fn = load_server(open(os.path.join(REPO, "server.py")).read(), "reply", url)
        asyncio.run(run(url, mod, fn))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")
