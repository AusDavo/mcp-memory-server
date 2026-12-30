"""Check find_related, which leans on planner and pgvector settings.

A Postgres or pgvector upgrade that drops one of those settings would make it
fail here first. Starts a throwaway pgvector container. No network or paid API
is used.

Run (needs Docker, asyncpg and the server's requirements):

    python tests/test_find_related.py

Exit code 0 on pass, 1 on any failed check.
"""
import asyncio
import json
import os
import random
import subprocess
import sys

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_search_iterative_scan import DIMS, REPO, check, failures, load_server, rand_vec, start_db  # noqa: E402

FILLER = 300


async def run(url, mod):
    fn = getattr(mod.find_related, "fn", mod.find_related)
    pool = await asyncpg.create_pool(url, min_size=1, max_size=1)
    try:
        schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({DIMS})")
        rng = random.Random(3)
        near = lambda v: [x + (rng.random() - 0.5) * 0.02 for x in v]  # noqa: E731
        a, b = rand_vec(rng), rand_vec(rng)
        rows = [("a1", a, ["x"]), ("a2", near(a), ["x"]), ("a3", near(a), ["x"]),
                ("b1", b, ["y"]), ("b2", near(b), ["y"])]
        rows += [(f"filler {i}", rand_vec(rng), ["x"]) for i in range(FILLER)]
        async with pool.acquire() as c:
            await c.execute(schema)
            await c.executemany(
                "INSERT INTO memories (content, embedding, tags) VALUES ($1, $2::vector, $3)",
                [(t, str(v), tags) for t, v, tags in rows])

        async def fake_pool():
            return pool

        mod.get_pool = fake_pool

        async def clusters(**kw):
            r = json.loads(await fn(threshold=0.95, **kw))
            return sorted(sorted(m["content_preview"] for m in c["memories"]) for c in r["clusters"])

        got = await clusters()
        check(got == [["a1", "a2", "a3"], ["b1", "b2"]], f"finds both clusters and no filler: {got}")
        got = await clusters(tags=["y"])
        check(got == [["b1", "b2"]], f"tags narrow it: {got}")
        got = await clusters(tags=["absent"])
        check(got == [], f"an unused tag finds nothing: {got}")
    finally:
        await pool.close()


if __name__ == "__main__":
    name, url = start_db()
    try:
        # Import before the event loop starts: the server runs its own at import.
        mod, _ = load_server(open(os.path.join(REPO, "server.py")).read(), "related", url)
        asyncio.run(run(url, mod))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")
