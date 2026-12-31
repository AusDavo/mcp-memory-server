"""Check that search_memory fills filtered and large searches on the HNSW path.

Starts a throwaway pgvector container, loads init.sql (as 768-dim) and 20,000
seeded random rows (50 with tag "rare", a different 50 with source
"rare-source"), turns off seq and bitmap scans on the test connection so the
vector leg must use the HNSW index, and calls the server's own search_memory
with a stubbed embedding. No network or paid API is used.

Run (needs Docker, asyncpg and the server's requirements):

    python tests/test_search_iterative_scan.py [--baseline REV]

--baseline REV also runs the same calls against server.py at REV and asserts
the shortfall shows there. Exit code 0 on pass, 1 on any failed check.
"""
import argparse
import asyncio
import importlib.util
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time

import asyncpg

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIMS, ROWS, RARE, SEED = 768, 20000, 50, 8
RESULT_KEYS = {"id", "content", "source", "tags", "similarity", "created_at"}
QUERY = "zzqx"
CASES = [("tags filter, limit 10", dict(limit=10, tags=["rare"]), 10),
         ("source filter, limit 10", dict(limit=10, source="rare-source"), 10),
         ("no filter, limit 50", dict(limit=50), 50)]

failures = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg)
    if not ok:
        failures.append(msg)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_db():
    port, name = free_port(), f"itscan-test-{os.getpid()}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=test",
                    "-e", "POSTGRES_DB=itscan", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg17"],
                   check=True, stdout=subprocess.DEVNULL)
    for _ in range(90):
        r = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", "itscan"],
                           capture_output=True)
        if r.returncode == 0:
            time.sleep(1)
            return name, f"postgresql://postgres:test@127.0.0.1:{port}/itscan"
        time.sleep(1)
    raise RuntimeError("database did not start")


def load_server(src, tag, database_url):
    os.environ["DATABASE_URL"] = database_url
    os.environ.setdefault("MCP_API_KEY", "test-only")
    os.environ.setdefault("OPENAI_API_KEY", "unused")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tmp:
        tmp.write(src)
    spec = importlib.util.spec_from_file_location(f"server_{tag}", tmp.name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.unlink(tmp.name)
    return mod, getattr(mod.search_memory, "fn", mod.search_memory)


def rand_vec(rng):
    return [rng.random() - 0.5 for _ in range(DIMS)]


async def load_db(pool):
    schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({DIMS})")
    rng = random.Random(SEED)
    rare_tag = set(range(0, ROWS, ROWS // RARE))
    rare_src = {i + 1 for i in rare_tag}
    async with pool.acquire() as c:
        await c.execute(schema)
        # Same index, built once after the load: much faster than growing it
        # row by row.
        index = await c.fetchval("SELECT pg_get_indexdef('idx_memories_embedding'::regclass)")
        await c.execute("DROP INDEX idx_memories_embedding")
        batch = []
        for i in range(ROWS):
            tags = ["rare"] if i in rare_tag else ["common"]
            src = "rare-source" if i in rare_src else "bulk"
            batch.append((f"row {i}", str(rand_vec(rng)), src, tags))
            if len(batch) == 1000 or i == ROWS - 1:
                await c.executemany(
                    "INSERT INTO memories (content, embedding, source, tags) VALUES ($1, $2::vector, $3, $4)",
                    batch)
                batch = []
        await c.execute(index)
        await c.execute("ANALYZE memories")


async def run_cases(mod, fn, pool, qvec):
    async def fake_embedding(text, *a, **k):
        return (qvec, False)

    async def fake_pool():
        return pool

    mod.get_embedding, mod.get_pool = fake_embedding, fake_pool
    out = {}
    for name, kwargs, _ in CASES:
        out[name] = json.loads(await fn(QUERY, **kwargs))
    return out


async def check_plan(pool, qvec):
    async with pool.acquire() as c:
        for label, where, arg in (("tags", "tags @> $2::text[]", ["rare"]),
                                  ("source", "source = $2", "rare-source")):
            plan = await c.fetch(
                f"EXPLAIN SELECT id, ROW_NUMBER() OVER (ORDER BY embedding <=> $1::vector) AS rank "
                f"FROM memories WHERE {where} ORDER BY embedding <=> $1::vector LIMIT 40",
                str(qvec), arg)
            text = "\n".join(r[0] for r in plan)
            check("Index Scan using idx_memories_embedding" in text, f"plan uses the HNSW index ({label} filter)")


def check_results(name, data, want, kwargs):
    res = data["results"]
    check(data["count"] == want and len(res) == want, f"{name}: count {data['count']} == {want}")
    check(set(data) == {"query", "count", "results"}, f"{name}: top-level keys unchanged")
    check(all(set(r) == RESULT_KEYS for r in res), f"{name}: result keys unchanged")
    check(all(r.get("keyword_mode") is None for r in res), f"{name}: vector leg only")
    if "tags" in kwargs:
        check(all("rare" in r["tags"] for r in res), f"{name}: every result has the tag")
    if "source" in kwargs:
        check(all(r["source"] == kwargs["source"] for r in res), f"{name}: every result has the source")
    check(all(a["similarity"] >= b["similarity"] for a, b in zip(res, res[1:])),
          f"{name}: results are in similarity order")


async def _keep_session(conn):
    # No reset on release, so a plain session SET would still show on the
    # next acquire and the leak check below can fail.
    pass


async def run(url, mod, fn, base):
    pool = await asyncpg.create_pool(url, min_size=1, max_size=1, reset=_keep_session,
                                     server_settings={"enable_seqscan": "off", "enable_bitmapscan": "off"})
    try:
        await load_db(pool)
        qvec = rand_vec(random.Random(SEED + 1))
        await check_plan(pool, qvec)
        # The default differs between pgvector versions (off before 1.0,
        # strict_order since), so start from a value neither it nor the server uses.
        async with pool.acquire() as c:
            await c.execute("SET hnsw.iterative_scan = relaxed_order")
        after = await run_cases(mod, fn, pool, qvec)
        for case, kwargs, want in CASES:
            check_results(case, after[case], want, kwargs)
        async with pool.acquire() as c:
            val = await c.fetchval("SHOW hnsw.iterative_scan")
        check(val == "relaxed_order", f"setting does not leak out of the transaction (got {val})")
        if base:
            async with pool.acquire() as c:
                await c.execute("SET hnsw.iterative_scan = off")
            before = await run_cases(base[0], base[1], pool, qvec)
            print(f"\n{'case':28} {'before':>7} {'after':>7}")
            for case, kwargs, want in CASES:
                b, a = before[case]["count"], after[case]["count"]
                print(f"{case:28} {b:>7} {a:>7}")
                check(b < want, f"baseline {case}: count {b} < {want}")
    finally:
        await pool.close()


def main(baseline):
    name, url = start_db()
    try:
        # The server validates key policy at import and runs its own event
        # loop for that, so import before this script starts one.
        mod, fn = load_server(open(os.path.join(REPO, "server.py")).read(), "work", url)
        base = None
        if baseline:
            src = subprocess.run(["git", "-C", REPO, "show", f"{baseline}:server.py"], check=True,
                                 capture_output=True, text=True).stdout
            base = load_server(src, "base", url)
        asyncio.run(run(url, mod, fn, base))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", help="git revision whose server.py is run for the before column")
    args = ap.parse_args()
    main(args.baseline)
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")
