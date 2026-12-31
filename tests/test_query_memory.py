"""Check query_memory's filters, counts, paging and errors.

Starts a throwaway pgvector container and calls the server's own query_memory.
No embedding, network or paid API is used.

Run (needs Docker, asyncpg and the server's requirements):

    python tests/test_query_memory.py

Exit code 0 on pass, 1 on any failed check.
"""
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_search_iterative_scan import DIMS, REPO, check, failures, load_server, start_db  # noqa: E402

# (content, source, tags, type, day of January 2026)
ROWS = [
    ("Backup job moved to 3am", "a", ["backup"], "decision", 1),
    ("Router 100% full, backup skipped", "a", ["backup", "net"], "observation", 2),
    ("snake_case names", "b", ["style"], "decision", 3),
    ("snakeXcase is different", "b", ["style"], None, 4),
    ("long " * 100, "b", [], "reference", 5),
]


async def run(url, mod):
    fn = getattr(mod.query_memory, "fn", mod.query_memory)
    pool = await asyncpg.create_pool(url, min_size=1, max_size=1)
    try:
        schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({DIMS})")
        async with pool.acquire() as c:
            await c.execute(schema)
            for content, source, tags, kind, day in ROWS:
                meta = {"ai": {"type": kind}} if kind else {}
                await c.execute(
                    "INSERT INTO memories (content, source, tags, metadata, created_at) "
                    "VALUES ($1, $2, $3, $4::jsonb, $5)",
                    content, source, tags, json.dumps(meta), datetime(2026, 1, day, tzinfo=timezone.utc))

        async def fake_pool():
            return pool

        async def no_embedding(*a, **k):
            raise AssertionError("query_memory must not embed")

        mod.get_pool, mod.get_embedding = fake_pool, no_embedding

        async def days(**kw):
            r = json.loads(await fn(**kw))
            return r["total"], [int(x["created_at"][8:10]) for x in r["results"]]

        async def fails(**kw):
            try:
                await fn(**kw)
            except mod.ToolError:
                return True
            return False

        for label, kw, want in [
            ("no filter lists everything, newest first", {}, (5, [5, 4, 3, 2, 1])),
            ("oldest first", {"order": "oldest"}, (5, [1, 2, 3, 4, 5])),
            ("text ignores case", {"text": "BACKUP"}, (2, [2, 1])),
            ("text needs every word, in any order", {"text": "skipped backup"}, (1, [2])),
            ("% is literal", {"text": "0%"}, (1, [2])),
            ("_ is literal", {"text": "snake_case"}, (1, [3])),
            ("blank text is no filter", {"text": "  "}, (5, [5, 4, 3, 2, 1])),
            ("tags must all match", {"tags": ["backup", "net"]}, (1, [2])),
            ("source", {"source": "b"}, (3, [5, 4, 3])),
            ("type", {"memory_type": "Decision"}, (2, [3, 1])),
            ("created_after is inclusive", {"created_after": "2026-01-04"}, (2, [5, 4])),
            ("created_before is exclusive", {"created_before": "2026-01-02"}, (1, [1])),
            ("offsets are honoured", {"created_after": "2026-01-05T10:00:00+10:00"}, (1, [5])),
            ("filters combine", {"memory_type": "decision", "created_after": "2026-01-02"}, (1, [3])),
            ("total covers every page", {"limit": 2, "offset": 2}, (5, [3, 2])),
            ("offset past the end", {"offset": 9}, (5, [])),
            ("limit is at least 1", {"limit": 0}, (5, [5])),
            ("no match", {"text": "absent"}, (0, [])),
        ]:
            got = await days(**kw)
            check(got == want, f"{label}: {got}")

        cut = json.loads(await fn(text="long"))["results"][0]
        check(len(cut["content"]) == 300 and cut["truncated"] is True, "long memories are cut and marked")
        whole = json.loads(await fn(text="long", full=True))["results"][0]
        check(len(whole["content"]) == 500 and "truncated" not in whole, "full returns the whole memory")

        check(await fails(created_after="last week"), "a bad date is an error")
        check(await fails(memory_type="nope"), "an unknown type is an error")
        check(await fails(order="random"), "an unknown order is an error")
        async def flat_embedding(*a, **k):
            return [1.0] + [0.0] * (DIMS - 1), False

        mod.get_embedding = flat_embedding
        await mod._store_memory_impl("stored", " Claude-Code ", None, None, force=True, action_items=[])
        check(await days(source="claude-code") == (1, [datetime.now(timezone.utc).day]), "source is trimmed and lower-cased on store")

        check("query_memory" not in mod.TAG_SCOPED_TOOLS, "a tag-limited key can't be given the tool")
    finally:
        await pool.close()


if __name__ == "__main__":
    name, url = start_db()
    try:
        # Import before the event loop starts: the server runs its own at import.
        mod, _ = load_server(open(os.path.join(REPO, "server.py")).read(), "query", url)
        asyncio.run(run(url, mod))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")
