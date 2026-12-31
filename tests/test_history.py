"""Check get_memory, memory_history, restore_memory and migration 004.

Starts a throwaway pgvector container and stubs embeddings. No network or paid
API is used.

Run (needs Docker, asyncpg and the server's requirements):

    python tests/test_history.py

Exit code 0 on pass, 1 on any failed check.
"""
import asyncio
import json
import os
import subprocess
import sys
import uuid

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_search_iterative_scan import DIMS, REPO, check, failures, load_server, start_db  # noqa: E402

OLD_CHECK = "'resolve', 'unresolve', 'restore')"


async def run(url, mod):
    tool = lambda n: getattr(getattr(mod, n), "fn", getattr(mod, n))  # noqa: E731
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)

    async def call(name, *a, **k):
        return json.loads(await tool(name)(*a, **k))

    async def fails(name, *a, **k):
        try:
            await tool(name)(*a, **k)
        except mod.ToolError:
            return True
        return False

    try:
        schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({DIMS})")
        check(schema.count(OLD_CHECK) == 1, "init.sql allows the restore op")
        async with pool.acquire() as c:
            # Start as an existing store does: without the restore op.
            await c.execute(schema.replace(OLD_CHECK, "'resolve', 'unresolve')"))

        async def fake_embedding(text, *a, **k):
            return [float(len(text)), 1.0] + [0.0] * (DIMS - 2), False

        async def fake_pool():
            return pool

        mod.get_embedding, mod.get_pool = fake_embedding, fake_pool

        async def vector(i):
            v = await pool.fetchval("SELECT embedding::text FROM memories WHERE id = $1", uuid.UUID(i))
            return float(v[1:].split(",")[0])

        one = (await call("store_memory", "first text", source="t", tags=["a"], action_items=["do it"]))["id"]
        two = (await call("store_memory", "x" * 400, source="t", force=True, action_items=[]))["id"]
        gone = str(uuid.uuid4())

        r = await call("get_memory", [two, one, gone, one])
        check([x["id"] for x in r["results"]] == [two, one] and r["not_found"] == [gone],
              "get_memory keeps the order asked for, drops repeats and names missing ids")
        check(len(r["results"][0]["content"]) == 400 and "updated_at" in r["results"][0], "get_memory returns whole text")
        check(await fails("get_memory", ["abcd1234"]) and await fails("get_memory", []), "bad or no ids are errors")

        await call("update_memory", one, content="second text", tags=["b"])
        await call("resolve_action_items", one, [0])
        h = await call("memory_history", one)
        check([e["op"] for e in h["events"]] == ["resolve", "update", "store"] and h["total"] == 3, "history is newest first")
        check(h["events"][1]["changed"] == ["content", "tags"], f"changed fields: {h['events'][1].get('changed')}")
        store_seq = h["events"][2]["seq"]
        e = await call("memory_history", one, seq=h["events"][1]["seq"])
        check(e["before"]["content"] == "first text" and e["after"]["content"] == "second text", "seq shows both sides")
        check((await call("memory_history", two, seq=store_seq))["status"] == "not_found", "another memory's seq is not found")

        before = await call("get_memory", [one])
        try:
            await tool("restore_memory")(one, store_seq)
            refused = False
        except asyncpg.CheckViolationError:
            refused = True
        check(refused and await call("get_memory", [one]) == before, "before migration 004 a restore fails and changes nothing")

        sql = open(os.path.join(REPO, "migrations", "004-restore-op.sql")).read()
        async with pool.acquire() as c:
            await c.execute(sql)
            await c.execute(sql)
        check(True, "migration 004 runs, twice")

        created = await pool.fetchval("SELECT created_at FROM memories WHERE id = $1", uuid.UUID(one))
        r = await call("restore_memory", one, store_seq)
        m = (await call("get_memory", [one]))["results"][0]
        check(r["status"] == "restored" and m["content"] == "first text" and m["tags"] == ["a"], "restores text and tags")
        check(m["open_action_items"] == [{"index": 0, "text": "do it"}], "restores the open action item")
        check(await vector(one) == len("first text"), "restore re-embeds the old text")
        check((await call("restore_memory", one, store_seq))["status"] == "no_changes", "a second restore changes nothing")
        h = await call("memory_history", one)
        check(h["events"][0]["op"] == "restore" and h["total"] == 4, "the restore is logged once")

        await call("delete_memory", one)
        h = await call("memory_history", one)
        check(h["events"][0]["op"] == "delete" and h["events"][0]["text"] == "first text", "history outlives a delete")
        await call("restore_memory", one, h["events"][0]["seq"])
        m = (await call("get_memory", [one]))["results"][0]
        now = await pool.fetchval("SELECT created_at FROM memories WHERE id = $1", uuid.UUID(one))
        check(m["content"] == "first text" and now == created, "a deleted memory comes back with its id and date")
        check((await call("restore_memory", gone, 1))["status"] == "not_found", "an unknown memory is not found")

        async with pool.acquire() as c:
            await c.execute("ALTER TABLE memory_events DISABLE TRIGGER memory_events_no_update_delete")
            await c.execute("UPDATE memory_events SET after = jsonb_build_object('id', memory_id) WHERE seq = $1", store_seq)
            await c.execute("ALTER TABLE memory_events ENABLE TRIGGER memory_events_no_update_delete")
        check(await fails("restore_memory", one, store_seq), "a purged event can't be restored")

        def allowed(source, *names):
            token = mod.auth_source_override.set(source)
            try:
                return [mod._may_use(n) for n in names]
            finally:
                mod.auth_source_override.reset(token)

        names = ("search_memory", "get_memory", "memory_history", "restore_memory")
        check(allowed(None, *names) == [True] * 4, "the primary key has every tool")
        check(allowed("plain", *names) == [True, True, False, False], "a scoped key doesn't get history or restore")
        mod.KEY_TOOL_POLICY["listed"] = {"memory_history"}
        check(allowed("listed", *names) == [False, False, True, False], "unless its tool list names them")
    finally:
        await pool.close()


if __name__ == "__main__":
    name, url = start_db()
    try:
        # Import before the event loop starts: the server runs its own at import.
        mod, _ = load_server(open(os.path.join(REPO, "server.py")).read(), "history", url)
        asyncio.run(run(url, mod))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")
