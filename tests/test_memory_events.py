"""Checks for the memory_events log.

Run from the repo root:  python tests/test_memory_events.py

Starts a throwaway pgvector container, stubs the embedder and metadata
extraction (no network, no paid API), prints one line per check and exits 1
if any check fails. The container is removed at the end.
"""

import asyncio
import datetime
import hashlib
import json
import math
import os
import random
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "test"

PASSED = 0
FAILED = 0


def check(name, ok, detail=""):
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"ok    {name}")
    else:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


# ─── Disposable database ─────────────────────────────────────────────────


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_db():
    port, name = free_port(), f"memevents-test-{os.getpid()}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-e", f"POSTGRES_PASSWORD={PASSWORD}",
         "-e", "POSTGRES_DB=main", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg17"],
        check=True, stdout=subprocess.DEVNULL)
    for _ in range(90):
        r = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", "main"],
                           capture_output=True)
        if r.returncode == 0:
            time.sleep(1)
            return name, port
        time.sleep(1)
    raise RuntimeError("database did not start")


def url(port, db):
    return f"postgresql://postgres:{PASSWORD}@127.0.0.1:{port}/{db}"


# ─── Environment, set before server.py is imported ───────────────────────

def prepare_env(database_url):
    for k in list(os.environ):
        if k.startswith("MCP_API_KEY") or k.startswith("MCP_KEY_") or k in ("OPENAI_API_KEY", "EMBEDDING_API_KEY"):
            del os.environ[k]
    os.environ["DATABASE_URL"] = database_url
    os.environ["MCP_API_KEY"] = "test-primary"
    os.environ["MCP_API_KEY_EXAMPLE"] = "test-scoped"
    os.environ["EMBEDDING_PROVIDER"] = "openai"
    os.environ["EMBEDDING_MODEL"] = "text-embedding-3-small"


def import_server(database_url):
    prepare_env(database_url)
    sys.path.insert(0, REPO)
    import server  # noqa: E402  (imports run asyncio.run, so no loop may be running)
    return server


def server_import_fails(env_extra, database_url):
    """Import server.py in a subprocess and return (returncode, stderr)."""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("MCP_API_KEY") or k.startswith("MCP_KEY_"))}
    env.update({"DATABASE_URL": database_url, "MCP_API_KEY": "test-primary", **env_extra})
    r = subprocess.run([sys.executable, "-c", "import server"], cwd=REPO, env=env,
                       capture_output=True, text=True)
    return r.returncode, r.stderr


# ─── Test helpers ────────────────────────────────────────────────────────


def stub_vector(text):
    rng = random.Random(hashlib.sha256(text.encode()).digest())
    v = [rng.gauss(0, 1) for _ in range(1536)]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


SNAP = ("jsonb_build_object('id', id, 'content', content, 'source', source, "
        "'tags', to_jsonb(tags), 'metadata', metadata, 'created_at', created_at, "
        "'updated_at', updated_at, 'embedding_model', embedding_model)")
KEYS = {"id", "content", "source", "tags", "metadata", "created_at", "updated_at", "embedding_model"}


async def main(port):
    import asyncpg
    import httpx
    from starlette.middleware import Middleware as StarletteMiddleware
    from starlette.requests import Request  # noqa: F401

    server = SERVER
    S = lambda name: getattr(getattr(server, name), "fn", getattr(server, name))  # unwrap tool
    store_memory, store_memories = S("store_memory"), S("store_memories")
    update_memory, delete_memory = S("update_memory"), S("delete_memory")
    resolve, unresolve = S("resolve_action_items"), S("unresolve_action_items")

    admin = await asyncpg.connect(url(port, "main"))
    for db in ("mig", "scratch"):
        await admin.execute(f"CREATE DATABASE {db}")
    await admin.close()

    init_sql = open(os.path.join(REPO, "init.sql")).read()
    migration_sql = open(os.path.join(REPO, "migrations", "003-memory-events.sql")).read()

    async def make_pool(db):
        return await asyncpg.create_pool(url(port, db), min_size=1, max_size=20,
                                         server_settings={"TimeZone": "UTC"})

    pool = await make_pool("main")
    async with pool.acquire() as c:
        await c.execute(init_sql)

    current = {"pool": pool}

    async def fake_pool():
        return current["pool"]

    calls = []
    gates = {}      # text -> Event the stub waits on
    entered = {}    # text -> Event set when the stub is entered

    async def fake_embedding(text, kind="doc"):
        calls.append(text)
        if text in entered:
            entered[text].set()
        if text in gates:
            await gates[text].wait()
        return stub_vector(text), False

    async def fake_extract(content):
        return {}

    def no_network():
        raise AssertionError("network call attempted")

    server.get_pool, server.get_embedding = fake_pool, fake_embedding
    server.extract_metadata, server.get_http_client = fake_extract, no_network

    async def q(sql, *a, p=None):
        async with (p or current["pool"]).acquire() as c:
            return await c.fetch(sql, *a)

    async def max_seq(p=None):
        return (await q("SELECT COALESCE(max(seq), 0) AS m FROM memory_events", p=p))[0]["m"]

    async def events_since(seq, p=None):
        rows = await q("SELECT seq, memory_id, op, actor, before, after, at FROM memory_events "
                       "WHERE seq > $1 ORDER BY seq", seq, p=p)
        return [{"seq": r["seq"], "memory_id": str(r["memory_id"]), "op": r["op"], "actor": r["actor"],
                 "before": json.loads(r["before"]) if r["before"] else None,
                 "after": json.loads(r["after"]) if r["after"] else None, "at": r["at"]} for r in rows]

    async def snapshot(mid, p=None):
        rows = await q(f"SELECT {SNAP} AS s FROM memories WHERE id = $1", mid, p=p)
        return json.loads(rows[0]["s"]) if rows else None

    async def raw_row(mid):
        r = (await q("SELECT content, tags, metadata, updated_at FROM memories WHERE id = $1", mid))[0]
        return tuple(r)

    async def new_memory(text, **kw):
        res = json.loads(await store_memory(text, force=True, **kw))
        assert res["status"] == "stored", res
        return res["id"]

    async def count_events():
        return (await q("SELECT count(*) AS n FROM memory_events"))[0]["n"]

    def one(evs, op, mid, actor="primary"):
        return len(evs) == 1 and evs[0]["op"] == op and evs[0]["memory_id"] == mid and evs[0]["actor"] == actor

    # ── Store paths ──
    s0 = await max_seq()
    res = json.loads(await store_memory("alpha note about gardens", tags=["Garden"]))
    mid = res["id"]
    evs = await events_since(s0)
    snap = await snapshot(mid)
    created = (await q("SELECT created_at FROM memories WHERE id = $1", mid))[0]["created_at"]
    check("1 store_memory writes one store event with the full row",
          one(evs, "store", mid) and evs[0]["before"] is None and evs[0]["after"] == snap
          and set(evs[0]["after"]) == KEYS and evs[0]["at"] == created, str(evs))

    s0 = await max_seq()
    res = json.loads(await store_memory("beta note about boats", source="someone-else"))
    evs = await events_since(s0)
    check("2 actor ignores client source on the primary key",
          one(evs, "store", res["id"]) and evs[0]["after"]["source"] == "someone-else", str(evs))

    s0 = await max_seq()
    items = [{"content": f"batch item number {i} about topic {i * 7}"} for i in range(5)]
    items.append({"content": "alpha note about gardens"})
    res = json.loads(await store_memories(items))
    evs = await events_since(s0)
    ids = {r["id"] for r in res["results"] if r.get("status") == "stored"}
    check("3 store_memories writes one event per new memory, none for the duplicate",
          res["summary"]["stored"] == 5 and res["summary"]["duplicates"] == 1
          and len(evs) == 5 and {e["memory_id"] for e in evs} == ids
          and all(e["op"] == "store" for e in evs), str(res["summary"]))

    s0 = await max_seq()
    res = json.loads(await store_memory("alpha note about gardens"))
    check("4 duplicate store writes no event",
          res["status"] == "duplicate_detected" and not await events_since(s0))

    # Webhook through the real ASGI app
    app = server.mcp.http_app(middleware=[StarletteMiddleware(server.BearerAuthMiddleware)])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        s0 = await max_seq()
        r = await client.post("/webhook/capture", json={"content": "webhook primary capture"},
                              headers={"Authorization": "Bearer test-primary"})
        evs = await events_since(s0)
        check("5a webhook with the primary key writes one store event",
              r.status_code == 200 and one(evs, "store", r.json()["id"]), f"{r.status_code} {r.text}")
        s0 = await max_seq()
        r = await client.post("/webhook/capture",
                              json={"content": "webhook scoped capture", "source": "other"},
                              headers={"Authorization": "Bearer test-scoped"})
        evs = await events_since(s0)
        check("5b webhook with a scoped key records actor example and forces the source",
              r.status_code == 200 and one(evs, "store", r.json()["id"], "example")
              and evs[0]["after"]["source"] == "example", f"{r.status_code} {r.text}")

    # The middleware sets the contextvar in this task; clear it for the checks below.
    server.auth_source_override.set(None)

    # Scoped actor on the other write paths
    token = server.auth_source_override.set("example")
    try:
        t = await new_memory("scoped actor target", action_items=["first", "second"])
        s0 = await max_seq()
        await update_memory(t, tags=["x"])
        await resolve(t, [0])
        await unresolve(t, [0])
        await delete_memory(t)
        evs = await events_since(s0)
    finally:
        server.auth_source_override.reset(token)
    check("6 update, resolve, unresolve and delete record the scoped actor",
          [e["op"] for e in evs] == ["update", "resolve", "unresolve", "delete"]
          and all(e["actor"] == "example" for e in evs), str(evs))

    # ── Update ──
    u = await new_memory("update target original text", tags=["a"], metadata={"k": 1})
    before = await snapshot(u)
    s0, n0 = await max_seq(), len(calls)
    res = json.loads(await update_memory(u, content="update target new text"))
    evs = await events_since(s0)
    after = await snapshot(u)
    at_rows = await q("SELECT e.at = (e.after->>'updated_at')::timestamptz AS ok FROM memory_events e "
                      "WHERE e.seq > $1", s0)
    at_ok = bool(at_rows) and at_rows[0]["ok"]
    check("7 content update: one event, before and after match the rows, embedder called once",
          res["status"] == "updated" and one(evs, "update", u) and evs[0]["before"] == before
          and evs[0]["after"] == after and before["content"] == "update target original text"
          and at_ok and len(calls) - n0 == 1, str(evs))

    for label, kw in [("tags", {"tags": ["b", "c"]}), ("metadata", {"metadata": {"z": 2}}),
                      ("action_items", {"action_items": ["do a thing"]})]:
        s0, n0 = await max_seq(), len(calls)
        res = json.loads(await update_memory(u, **kw))
        evs = await events_since(s0)
        check(f"8 {label}-only update writes one event and does not embed",
              res["status"] == "updated" and one(evs, "update", u) and len(calls) == n0, str(evs))

    stored = await snapshot(u)
    keys7 = {"id", "content_preview", "source", "tags", "metadata", "created_at", "updated_at"}
    for label, kw, want in [("same tags", {"tags": stored["tags"]}, "updated"),
                            ("empty metadata", {"metadata": {}}, "updated"),
                            ("same content only", {"content": stored["content"]}, "no_changes"),
                            ("nothing supplied", {}, "no_changes")]:
        s0 = await max_seq()
        res = json.loads(await update_memory(u, **kw))
        evs = await events_since(s0)
        shape = set(res) - {"status"} == keys7 if want == "updated" else set(res) == {"status", "id"}
        check(f"9 update with {label}: {want}, no event, row untouched",
              res["status"] == want and shape and not evs and await snapshot(u) == stored, str(res))
        if want == "updated":
            check(f"9 update with {label}: result carries the stored updated_at",
                  res["updated_at"] == (await q("SELECT updated_at FROM memories WHERE id = $1", u))[0][0].isoformat())

    s0 = await max_seq()
    ghost = "00000000-0000-0000-0000-000000000001"
    res = json.loads(await update_memory(ghost, tags=["x"]))
    check("10 update of an unknown id: not_found, no event",
          res["status"] == "not_found" and not await events_since(s0))

    # ── Delete ──
    d = await new_memory("delete target text")
    before = await snapshot(d)
    s0 = await max_seq()
    res = json.loads(await delete_memory(d))
    evs = await events_since(s0)
    still = await q("SELECT 1 FROM memory_events WHERE memory_id = $1", d)
    check("11 delete writes one event with before set and after null, and events survive",
          res["status"] == "deleted" and one(evs, "delete", d) and evs[0]["before"] == before
          and evs[0]["after"] is None and await snapshot(d) is None and len(still) == 2, str(evs))
    s0 = await max_seq()
    res = json.loads(await delete_memory(ghost))
    check("12 delete of an unknown id: not_found, no event",
          res["status"] == "not_found" and not await events_since(s0))

    # ── Resolve and unresolve ──
    r = await new_memory("resolve target text", action_items=["one", "two", "three"])
    s0 = await max_seq()
    res = json.loads(await resolve(r, [1], reason=None))
    evs = await events_since(s0)
    check("13 resolve writes one event with the index resolved",
          res["status"] == "updated" and one(evs, "resolve", r)
          and evs[0]["after"]["metadata"]["ai"]["resolved_indices"] == [1], str(evs))

    # Invalid indices only: memory with no resolved_indices key, and one with it.
    fresh = await new_memory("fresh action items memory", action_items=["only"])
    for label, target in [("no resolved_indices key", fresh), ("existing resolved_indices", r)]:
        s0, row0 = await max_seq(), await raw_row(target)
        res = json.loads(await resolve(target, [99]))
        check(f"14 resolve with only invalid indices ({label}): no event, row untouched",
              res["status"] == "updated" and res["invalid_indices"] == [99]
              and not await events_since(s0) and await raw_row(target) == row0, str(res))

    s0, row0 = await max_seq(), await raw_row(fresh)
    res = json.loads(await resolve(fresh, [99], reason="x", evidence_id="e"))
    check("14b resolve with only invalid indices and a reason: no event, row untouched",
          res["status"] == "updated" and res["invalid_indices"] == [99]
          and not await events_since(s0) and await raw_row(fresh) == row0, str(res))

    s0, row0 = await max_seq(), await raw_row(r)
    json.loads(await resolve(r, [1]))
    check("15a resolve of an already resolved index without a reason: no event",
          not await events_since(s0) and await raw_row(r) == row0)
    s0 = await max_seq()
    json.loads(await resolve(r, [1], reason="done"))
    evs = await events_since(s0)
    check("15b resolve of a resolved index with a reason: one event (the note changed)",
          one(evs, "resolve", r) and evs[0]["after"]["metadata"]["ai"]["resolutions"]["1"]["reason"] == "done",
          str(evs))

    plain = await new_memory("plain memory without action items")
    s0 = await max_seq()
    a = json.loads(await resolve(plain, [0]))
    b = json.loads(await resolve(ghost, [0]))
    check("16 resolve on no_action_items and not_found: no event",
          a["status"] == "no_action_items" and b["status"] == "not_found" and not await events_since(s0))

    s0 = await max_seq()
    res = json.loads(await unresolve(r, [1]))
    evs = await events_since(s0)
    check("17a unresolve of a resolved index writes one event",
          res["status"] == "updated" and one(evs, "unresolve", r)
          and evs[0]["after"]["metadata"]["ai"]["resolved_indices"] == []
          and "resolutions" in evs[0]["before"]["metadata"]["ai"]
          and "resolutions" not in evs[0]["after"]["metadata"]["ai"], str(evs))
    s0, row0 = await max_seq(), await raw_row(r)
    res = json.loads(await unresolve(r, [2]))
    check("17b unresolve of an index that is not resolved: no event, row untouched",
          res["status"] == "updated" and not await events_since(s0) and await raw_row(r) == row0)
    s0, row0 = await max_seq(), await raw_row(plain)
    res = json.loads(await unresolve(plain, [0]))
    check("17c unresolve on a memory with no metadata.ai: no event, row untouched, same result",
          res == {"status": "updated", "id": plain, "open": [], "resolved": []}
          and not await events_since(s0) and await raw_row(plain) == row0, str(res))

    empty = await new_memory("memory with an empty resolutions map", action_items=["x"])
    await q("UPDATE memories SET metadata = jsonb_set(metadata, '{ai,resolutions}', '{}'::jsonb) WHERE id = $1",
            empty)
    s0, row0 = await max_seq(), await raw_row(empty)
    res = json.loads(await unresolve(empty, [0]))
    check("17d unresolve that clears nothing keeps a stored empty resolutions map: no event",
          res["status"] == "updated" and not await events_since(s0) and await raw_row(empty) == row0, str(res))

    # ── Append-only ──
    n = await count_events()
    one_id = next(iter(r["id"] for r in await q("SELECT id FROM memory_events LIMIT 1")), None)
    for label, stmt, args in [("UPDATE", "UPDATE memory_events SET actor = 'x'", ()),
                              ("UPDATE one row", "UPDATE memory_events SET actor = 'x' WHERE id = $1", (one_id,)),
                              ("DELETE", "DELETE FROM memory_events", ()),
                              ("TRUNCATE", "TRUNCATE memory_events", ())]:
        try:
            await q(stmt, *args)
            raised = False
        except asyncpg.PostgresError as e:
            raised = "append-only" in str(e)
        check(f"18 {label} on memory_events raises and changes nothing", raised and await count_events() == n)

    # ── Transactionality ──
    real_record = getattr(server, "_record_event", None)

    async def boom(*a, **k):
        raise RuntimeError("event insert failed")

    tgt = await new_memory("rollback target", action_items=["x"])
    before = await snapshot(tgt)
    total = (await q("SELECT count(*) AS n FROM memories"))[0]["n"]
    server._record_event = boom
    failures = {}
    try:
        for label, coro in [("store", store_memory("rollback new memory text", force=True)),
                            ("update", update_memory(tgt, tags=["new"])),
                            ("delete", delete_memory(tgt)),
                            ("resolve", resolve(tgt, [0]))]:
            try:
                await coro
                failures[label] = False
            except RuntimeError:
                failures[label] = True
    finally:
        server._record_event = real_record
    check("19 a failing event insert raises and rolls the change back",
          all(failures.values()) and await snapshot(tgt) == before
          and (await q("SELECT count(*) AS n FROM memories"))[0]["n"] == total, str(failures))

    # ── Concurrency ──
    c = await new_memory("concurrent resolve target", action_items=[f"item {i}" for i in range(10)])
    s0 = await max_seq()
    await asyncio.gather(*[resolve(c, [i]) for i in range(10)])
    evs = await events_since(s0)
    final = await snapshot(c)
    chain = all(evs[i]["before"] == evs[i - 1]["after"] for i in range(1, len(evs)))
    check("20 ten concurrent resolves all land, with one event each and an unbroken chain",
          final["metadata"]["ai"]["resolved_indices"] == list(range(10)) and len(evs) == 10
          and all(e["memory_id"] == c and e["op"] == "resolve" for e in evs)
          and chain and evs[-1]["after"] == final, str([e["op"] for e in evs]))

    # 21: the lock is not held across the embedding call
    l = await new_memory("lock test original")
    text_a = "lock test new content A"
    gates[text_a], entered[text_a] = asyncio.Event(), asyncio.Event()
    s0 = await max_seq()
    first = asyncio.create_task(update_memory(l, content=text_a))
    await asyncio.wait_for(entered[text_a].wait(), 10)
    try:
        second = json.loads(await asyncio.wait_for(update_memory(l, tags=["during"]), 5))
        finished = second["status"] == "updated"
    except asyncio.TimeoutError:
        finished = False
    gates[text_a].set()
    first_res = json.loads(await asyncio.wait_for(first, 10))
    evs = await events_since(s0)
    final = await snapshot(l)
    check("21 another update completes while update_memory waits on the embedder",
          finished and first_res["status"] == "updated" and len(evs) == 2
          and evs[1]["before"] == evs[0]["after"] and final["content"] == text_a
          and final["tags"] == ["during"] and evs[1]["after"] == final, str(evs))

    # 22: the content is already there when the lock is taken
    m22 = await new_memory("recheck original")
    text_b = "recheck new content B"
    ev_b = asyncio.Event()
    gates[text_b], entered[text_b] = ev_b, asyncio.Event()
    s0 = await max_seq()
    first = asyncio.create_task(update_memory(m22, content=text_b))
    await asyncio.wait_for(entered[text_b].wait(), 10)
    del gates[text_b]  # the second call must not block
    await update_memory(m22, content=text_b)
    ev_b.set()
    first_res = json.loads(await asyncio.wait_for(first, 10))
    evs = await events_since(s0)
    check("22 content already updated by another call: no_changes, one event in total",
          first_res["status"] == "no_changes" and len(evs) == 1 and evs[0]["after"]["content"] == text_b,
          str(first_res))

    # 23: content changed under a call that did not embed
    m23 = await new_memory("recheck X text")
    x_text = "recheck X text"
    s0, n0 = await max_seq(), len(calls)
    holder = await pool.acquire()
    tx = holder.transaction()
    await tx.start()
    await holder.fetchrow("SELECT id FROM memories WHERE id = $1 FOR UPDATE", m23)
    task = asyncio.create_task(update_memory(m23, content=x_text, tags=["t"]))
    # content equals the stored text and a tag change is supplied, so this call
    # does not embed. Change the content under it first.
    waiting = False
    for _ in range(100):
        rows = await q("SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                       "AND query ILIKE '%FOR UPDATE%' AND pid <> pg_backend_pid()")
        if rows:
            waiting = True
            break
        await asyncio.sleep(0.1)
    await holder.execute("UPDATE memories SET content = 'recheck Y text' WHERE id = $1", m23)
    await tx.commit()
    await pool.release(holder)
    res = json.loads(await asyncio.wait_for(task, 10))
    evs = await events_since(s0)
    final = await snapshot(m23)
    check("23 content changed while waiting on the lock: content restored, one embedding, one event",
          waiting and res["status"] == "updated" and final["content"] == x_text
          and calls[n0:] == [x_text] and len(evs) == 1
          and evs[0]["before"]["content"] == "recheck Y text" and evs[0]["after"]["content"] == x_text,
          f"waiting={waiting} calls={calls[n0:]} evs={evs}")

    # ── Migration and backfill ──
    mig = await make_pool("mig")
    async with mig.acquire() as cn:
        await cn.execute(init_sql)
        for i in range(5):
            await cn.execute(
                "INSERT INTO memories (content, embedding, embedding_model, source, tags, metadata, created_at) "
                "VALUES ($1, $2::vector, 'text-embedding-3-small', 'seed', $3, $4::jsonb, $5)",
                f"seeded memory {i}", str(stub_vector(f"seeded memory {i}")),
                ["t1", "t2"] if i == 0 else [], json.dumps({"n": i, "ai": {"action_items": ["a"]}}) if i == 0 else "{}",
                None if i == 1 else datetime.datetime(2026, 1, 1 + i, tzinfo=datetime.timezone.utc))
        await cn.execute("DROP TABLE memory_events")
        await cn.execute("DROP FUNCTION memory_events_append_only()")
        await cn.execute(migration_sql)
    evs = await events_since(0, p=mig)
    rows = await q("SELECT id, created_at FROM memories", p=mig)
    created = {str(r["id"]): r["created_at"] for r in rows}
    snaps_ok = True
    at_ok = True
    for e in evs:
        snaps_ok &= e["after"] == await snapshot(e["memory_id"], p=mig)
        if created[e["memory_id"]] is not None:
            at_ok &= e["at"] == created[e["memory_id"]]
    check("24 migration backfills one store event per memory",
          len(evs) == 5 and {e["memory_id"] for e in evs} == set(created)
          and all(e["op"] == "store" and e["actor"] == "backfill" and e["before"] is None for e in evs)
          and snaps_ok and at_ok, str(evs[:1]))

    async with mig.acquire() as cn:
        await cn.execute(migration_sql)
    twice = len(await events_since(0, p=mig))
    async with mig.acquire() as cn:
        await cn.execute("INSERT INTO memories (content, embedding_model) VALUES ('sixth', 'text-embedding-3-small')")
        await cn.execute(migration_sql)
    thrice = len(await events_since(0, p=mig))
    check("25 migration rerun is idempotent and picks up a new row",
          twice == 5 and thrice == 6, f"{twice} {thrice}")

    async def schema_facts(p):
        cols = await q("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                       "WHERE table_name = 'memory_events' ORDER BY column_name", p=p)
        idx = await q("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'memory_events' ORDER BY 1", p=p)
        cons = await q("SELECT conname, pg_get_constraintdef(oid) AS d FROM pg_constraint "
                       "WHERE conrelid = 'memory_events'::regclass ORDER BY 1", p=p)
        trg = await q("SELECT tgname, pg_get_triggerdef(oid) AS d FROM pg_trigger "
                      "WHERE tgrelid = 'memory_events'::regclass AND NOT tgisinternal ORDER BY 1", p=p)
        fn = await q("SELECT prosrc FROM pg_proc WHERE proname = 'memory_events_append_only'", p=p)
        return [[tuple(r) for r in x] for x in (cols, idx, cons, trg, fn)]

    async with mig.acquire() as cn:
        await cn.execute(open(os.path.join(REPO, "migrations", "004-restore-op.sql")).read())
    check("26 migrations and init.sql produce the same table",
          await schema_facts(mig) == await schema_facts(pool))

    current["pool"] = mig
    target = (await q("SELECT id FROM memories WHERE content = 'seeded memory 0'"))[0]["id"]
    target = str(target)
    first_ev = [e for e in await events_since(0, p=mig) if e["memory_id"] == target][0]
    s0 = await max_seq()
    await update_memory(target, tags=["after-backfill"])
    evs = await events_since(s0)
    check("27 update after backfill: before equals the backfill after",
          one(evs, "update", target) and evs[0]["before"] == first_ev["after"], f"{first_ev['after']} {evs}")

    # ── Startup and key names ──
    scratch = await make_pool("scratch")
    async with scratch.acquire() as cn:
        await cn.execute(init_sql)
        await cn.execute("DROP TABLE memory_events")
    old_url, old_calls = server.DATABASE_URL, len(calls)
    server.DATABASE_URL = url(port, "scratch")
    try:
        await server.check_embedding_config()
        msg = None
    except SystemExit as e:
        msg = str(e)
    finally:
        server.DATABASE_URL = old_url
    check("28 startup refuses to run without memory_events",
          msg is not None and "migrations/003-memory-events.sql" in msg and len(calls) == old_calls, str(msg))

    for name in ("PRIMARY", "BACKFILL"):
        rc, err = await asyncio.to_thread(server_import_fails, {f"MCP_API_KEY_{name}": "x"}, url(port, "main"))
        check(f"29 MCP_API_KEY_{name} is refused as a scoped key name",
              rc != 0 and f"MCP_API_KEY_{name}" in err and "reserved" in err, err[-200:])

    # ── Purge runbook ──
    current["pool"] = pool
    p1 = await new_memory("purge target secret-phrase-one", tags=["secret-tag-one"])
    p2 = await new_memory("other memory kept intact")
    await update_memory(p1, content="purge target secret-phrase-two")
    await delete_memory(p1)
    other_before = await q("SELECT * FROM memory_events WHERE memory_id = $1 ORDER BY seq", p2)
    old_rows = await q("SELECT seq, at, op, actor FROM memory_events WHERE memory_id = $1 ORDER BY seq", p1)
    readme = open(os.path.join(REPO, "README.md")).read()
    block = [b for b in readme.split("```sql")[1:] if "DISABLE TRIGGER" in b][0].split("```")[0]
    block = block.replace("<memory-uuid>", p1)
    async with pool.acquire() as cn:
        await cn.execute(block)
    new_rows = await q("SELECT seq, at, op, actor FROM memory_events WHERE memory_id = $1 ORDER BY seq", p1)
    snaps = await q("SELECT before, after FROM memory_events WHERE memory_id = $1 ORDER BY seq", p1)
    parsed = [json.loads(v) for r in snaps for v in r if v is not None]
    leaked = (await q("SELECT count(*) AS n FROM memory_events WHERE before::text LIKE '%secret-%' "
                      "OR after::text LIKE '%secret-%'"))[0]["n"]
    other_after = await q("SELECT * FROM memory_events WHERE memory_id = $1 ORDER BY seq", p2)
    try:
        await q("UPDATE memory_events SET actor = 'x'")
        still_guarded = False
    except asyncpg.PostgresError:
        still_guarded = True
    check("30 purge runbook redacts one memory's events and re-enables the trigger",
          [tuple(r) for r in old_rows] == [tuple(r) for r in new_rows] and len(new_rows) == 3
          and all(set(x) == {"id", "purged_at"} for x in parsed) and leaked == 0
          and [tuple(r) for r in other_before] == [tuple(r) for r in other_after] and still_guarded)

    # ── Tool surface ──
    names = sorted(t.name for t in await server.mcp.list_tools())
    # Update this list when a change adds a tool.
    check("31 tool surface is the expected sixteen",
          names == sorted(["store_memory", "store_memories", "search_memory", "delete_memory", "update_memory",
                           "find_related", "list_recent", "memory_stats", "weekly_review",
                           "resolve_action_items", "unresolve_action_items", "open_action_items",
                           "query_memory", "get_memory", "memory_history", "restore_memory"]), str(names))

    for p in (pool, mig, scratch):
        await p.close()


if __name__ == "__main__":
    name, port = start_db()
    try:
        SERVER = import_server(url(port, "main"))
        asyncio.run(main(port))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{PASSED} passed, {FAILED} failed")
    sys.exit(1 if FAILED else 0)
