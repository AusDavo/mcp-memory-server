#!/usr/bin/env python3
"""Checks for the open_action_items tool.

A plain asyncio script: it starts a throwaway pgvector container, loads
init.sql, inserts memories with backdated timestamps and calls the tool
functions in server.py directly. Prints one line per check and exits non-zero
if any fail.

Usage (from the repo root):
    python tests/test_open_action_items.py

Needs Docker and the packages in requirements.txt. No network calls: the
embedding and metadata functions are replaced by ones that raise.
"""
import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

POLICY_PREFIXES = ("MCP_API_KEY_", "MCP_KEY_TOOLS_", "MCP_KEY_TAGS_")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)


# ─── Disposable database ─────────────────────────────────────────────────


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_db() -> tuple[str, str]:
    port, name = free_port(), f"memtest-{os.getpid()}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=test",
                    "-e", "POSTGRES_DB=memtest", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg17"],
                   check=True, stdout=subprocess.DEVNULL)
    url = f"postgresql://postgres:test@127.0.0.1:{port}/memtest"
    for _ in range(60):
        r = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", "memtest"],
                           capture_output=True)
        if r.returncode == 0:
            time.sleep(1)
            return name, url
        time.sleep(1)
    raise RuntimeError("database did not start")


def stop_db(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# ─── Load server.py from the working tree ────────────────────────────────


def load_server(database_url: str):
    for k in list(os.environ):
        if k.startswith(POLICY_PREFIXES) or k == "OPENAI_API_KEY":
            os.environ.pop(k)
    os.environ["DATABASE_URL"] = database_url
    os.environ["MCP_API_KEY"] = "test-only"
    spec = importlib.util.spec_from_file_location("server_under_test", os.path.join(REPO, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fn(mod, name):
    f = getattr(mod, name)
    return getattr(f, "fn", f)


# ─── Fixtures ────────────────────────────────────────────────────────────

ITEMS = ["water the ferns", "return the library book", "book the kayak lesson", "fix the bike tyre"]


def ai(items, resolved=None, resolutions=None):
    out: dict = {"action_items": items}
    if resolved is not None:
        out["resolved_indices"] = resolved
    if resolutions is not None:
        out["resolutions"] = resolutions
    return {"ai": out}


async def seed(pool, content="note", source="test-a", tags=(), metadata=None, created=0.0, updated=None,
               raw_metadata=None, null_metadata=False):
    """Insert one memory. created and updated are days ago."""
    updated = created if updated is None else updated
    mid = uuid.uuid4()
    if null_metadata:
        meta = None
    elif raw_metadata is not None:
        meta = raw_metadata
    else:
        meta = json.dumps(metadata if metadata is not None else {})
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO memories (id, content, source, tags, metadata, created_at, updated_at) "
            "VALUES ($1, $2, $3, $4, $5::jsonb, now() - make_interval(secs => $6), now() - make_interval(secs => $7))",
            mid, content, source, list(tags), meta, created * 86400.0, updated * 86400.0)
    return str(mid)


async def wipe(pool):
    async with pool.acquire() as c:
        await c.execute("TRUNCATE memories")


def j(s):
    return json.loads(s)


def key(i):
    return (i["memory_id"], i["index"])


# ─── Cases ───────────────────────────────────────────────────────────────


async def run_cases(mod, pool):
    oai = fn(mod, "open_action_items")
    resolve = fn(mod, "resolve_action_items")
    unresolve = fn(mod, "unresolve_action_items")
    update = fn(mod, "update_memory")
    weekly = fn(mod, "weekly_review")

    # 1. Old item appears, and weekly_review does not show it.
    await wipe(pool)
    m = await seed(pool, metadata=ai(ITEMS[:2]), created=400)
    r = j(await oai())
    day = (await pool.fetchval("SELECT to_char(created_at, 'YYYY-MM-DD') FROM memories WHERE id = $1", m))
    want = [{"memory_id": m, "index": 0, "date": day, "text": ITEMS[0]},
            {"memory_id": m, "index": 1, "date": day, "text": ITEMS[1]}]
    check("1 old items appear with the weekly_review shape", r["items"] == want, str(r))
    w = j(await weekly(days=7))
    check("1 weekly_review does not show them", w["action_items"] == [], str(w["action_items"]))

    # 2. Default order is oldest.
    await wipe(pool)
    a = await seed(pool, metadata=ai(ITEMS[:2]), created=400)
    b = await seed(pool, metadata=ai(ITEMS[:2]), created=30)
    c = await seed(pool, metadata=ai(ITEMS[:2]), created=1)
    r = j(await oai())
    got = [key(i) for i in r["items"]]
    check("2 default order is oldest first", got == [(a, 0), (a, 1), (b, 0), (b, 1), (c, 0), (c, 1)]
          and r["order"] == "oldest", str(got))

    # 3. order newest, and whitespace and case are tolerated.
    for o in ("newest", " Newest "):
        r = j(await oai(order=o))
        got = [key(i) for i in r["items"]]
        check(f"3 order={o!r} reverses memories, indices ascend",
              got == [(c, 0), (c, 1), (b, 0), (b, 1), (a, 0), (a, 1)] and r["order"] == "newest", str(got))

    # 4. Bad order.
    r = j(await oai(order="priority"))
    check("4 bad order is an error with no items", r.get("status") == "error" and "items" not in r, str(r))

    # 5. Resolved hidden by default.
    await wipe(pool)
    m = await seed(pool, metadata=ai(ITEMS[:2]), created=40)
    await resolve(m, [0])
    r = j(await oai())
    check("5 resolved item hidden by default",
          [key(i) for i in r["items"]] == [(m, 1)] and r["total_open"] == 1 and "resolved" not in r, str(r))

    # 6. Fully resolved memory contributes nothing.
    await resolve(m, [1])
    r = j(await oai())
    check("6 fully resolved memory contributes nothing", r["items"] == [] and r["total_open"] == 0, str(r))

    # 7. Unresolve brings the item back.
    await unresolve(m, [0])
    r = j(await oai())
    check("7 unresolve brings the item back", [key(i) for i in r["items"]] == [(m, 0)], str(r))

    # 8. update_memory replaces the items and resets resolution.
    await resolve(m, [0])
    await update(m, action_items=["wash the car", "email the plumber"])
    r = j(await oai())
    check("8 update_memory items show as open",
          [i["text"] for i in r["items"]] == ["wash the car", "email the plumber"], str(r))

    # 9. Resolved with a note.
    await wipe(pool)
    m = await seed(pool, metadata=ai(ITEMS[:2]), created=40)
    ev = str(uuid.uuid4())
    await resolve(m, [1], reason="done: shipped", evidence_id=ev)
    note_at = j(await pool.fetchval("SELECT metadata FROM memories WHERE id = $1", m))["ai"]["resolutions"]["1"]["at"]
    r = j(await oai(include_resolved=True))
    res = r["resolved"]
    ok = (len(res) == 1 and res[0]["resolved"] is True and res[0]["at"] == note_at
          and res[0]["reason"] == "done: shipped" and res[0]["evidence_id"] == ev
          and "approximate" not in res[0] and res[0]["index"] == 1)
    check("9 resolved entry with note uses the stored time", ok, str(res))
    check("9 resolved item is not in items", [key(i) for i in r["items"]] == [(m, 0)], str(r["items"]))

    # 10. Resolved without a note falls back to updated_at.
    await wipe(pool)
    m = await seed(pool, metadata=ai(ITEMS[:2]), created=40)
    await resolve(m, [0])
    upd = await pool.fetchval("SELECT updated_at FROM memories WHERE id = $1", m)
    r = j(await oai(include_resolved=True))
    res = r["resolved"]
    ok = (len(res) == 1 and res[0].get("approximate") is True and "reason" not in res[0]
          and res[0]["at"] == upd.isoformat(timespec="seconds"))
    check("10 resolved without a note is approximate", ok, str(res))

    # 11. Window.
    await wipe(pool)
    old_at = j(await pool.fetchval("SELECT to_jsonb(now() - interval '30 days')"))
    m1 = await seed(pool, metadata=ai(ITEMS[:1], resolved=[0], resolutions={"0": {"at": old_at, "reason": "done"}}),
                    created=90, updated=1)
    m2 = await seed(pool, metadata=ai(ITEMS[:1], resolved=[0]), created=90, updated=30)
    r = j(await oai(include_resolved=True))
    check("11 default window hides old resolutions", r["resolved"] == [] and r["total_resolved"] == 0, str(r))
    r = j(await oai(include_resolved=True, resolved_days=60))
    check("11 wider window shows both", {i["memory_id"] for i in r["resolved"]} == {m1, m2}
          and r["total_resolved"] == 2 and r["resolved_days"] == 60, str(r))

    # 12. Resolved order is most recent first and ignores order.
    await wipe(pool)
    ids = {}
    for days_ago in (1, 3, 2):
        at = j(await pool.fetchval("SELECT to_jsonb(now() - make_interval(days => $1))", days_ago))
        ids[days_ago] = await seed(pool, metadata=ai(ITEMS[:1], resolved=[0], resolutions={"0": {"at": at}}),
                                   created=20 + days_ago)
    for o in ("oldest", "newest"):
        r = j(await oai(include_resolved=True, order=o))
        check(f"12 resolved most recent first with order={o}",
              [i["memory_id"] for i in r["resolved"]] == [ids[1], ids[2], ids[3]], str(r["resolved"]))

    # 13. Malformed notes.
    await wipe(pool)
    m1 = await seed(pool, metadata=ai(ITEMS[:1], resolved=[0], resolutions="oops"), created=30, updated=0.5)
    m2 = await seed(pool, metadata=ai(ITEMS[:1], resolved=[0], resolutions={"0": {"at": "not a date"}}),
                    created=30, updated=0.5)
    r = j(await oai(include_resolved=True))
    check("13 malformed notes fall back to updated_at",
          {i["memory_id"] for i in r["resolved"]} == {m1, m2}
          and all(i.get("approximate") is True for i in r["resolved"]), str(r))

    # 14. Out-of-range resolved index.
    await wipe(pool)
    m = await seed(pool, metadata=ai(ITEMS[:2], resolved=[0, 7]), created=10, updated=0.5)
    r = j(await oai())
    check("14 out-of-range index is ignored", [key(i) for i in r["items"]] == [(m, 1)], str(r))
    r = j(await oai(include_resolved=True))
    check("14 out-of-range index is not listed as resolved",
          [key(i) for i in r["resolved"]] == [(m, 0)], str(r["resolved"]))

    # 15. Tags.
    await wipe(pool)
    ta = await seed(pool, metadata=ai(ITEMS[:1]), tags=["a"], created=3)
    tab = await seed(pool, metadata=ai(ITEMS[:1]), tags=["a", "b"], created=2)
    tb = await seed(pool, metadata=ai(ITEMS[:1]), tags=["b"], created=1)
    got = lambda r: [i["memory_id"] for i in r["items"]]
    check("15 tags=[a]", got(j(await oai(tags=["a"]))) == [ta, tab])
    check("15 tags=[a, b]", got(j(await oai(tags=["a", "b"]))) == [tab])
    check("15 tags are normalised", got(j(await oai(tags=[" A "]))) == [ta, tab])

    # 16. Source.
    await wipe(pool)
    sa = await seed(pool, metadata=ai(ITEMS[:1]), source="test-a", created=2)
    sb = await seed(pool, metadata=ai(ITEMS[:1]), source="test-b", created=1)
    check("16 source is an exact match", got(j(await oai(source="test-b"))) == [sb])
    r = j(await oai(source="nope"))
    check("16 unknown source is empty", r["items"] == [] and r["total_open"] == 0, str(r))

    # 17. Tags and source together.
    await wipe(pool)
    x = await seed(pool, metadata=ai(ITEMS[:1]), source="test-a", tags=["a"], created=3)
    await seed(pool, metadata=ai(ITEMS[:1]), source="test-b", tags=["a"], created=2)
    await seed(pool, metadata=ai(ITEMS[:1]), source="test-a", tags=["b"], created=1)
    check("17 tags and source are ANDed", got(j(await oai(tags=["a"], source="test-a"))) == [x])

    # 18. Limit counts items.
    await wipe(pool)
    mems = [await seed(pool, metadata=ai(ITEMS), created=10 - n) for n in range(3)]
    r = j(await oai(limit=5))
    check("18 limit counts items", r["count"] == 5 and len(r["items"]) == 5 and r["total_open"] == 12
          and r["truncated"] is True and key(r["items"][4]) == (mems[1], 0), str(r))
    r = j(await oai(limit=12))
    check("18 exact fit is not truncated", r["truncated"] is False and r["count"] == 12, str(r))

    # 19. Clamps.
    r = j(await oai(limit=0))
    check("19 limit=0 returns one item", r["count"] == 1 and r["total_open"] == 12, str(r))
    await wipe(pool)
    for n in range(25):
        await seed(pool, metadata=ai(ITEMS + ITEMS + ITEMS[:2]), created=n + 1)
    r = j(await oai(limit=10000))
    check("19 limit is capped at 200", r["count"] == 200 and r["total_open"] == 250 and r["truncated"], str(r["count"]))
    await wipe(pool)
    await seed(pool, metadata=ai(ITEMS[:1], resolved=[0]), created=5, updated=0.5)
    r = j(await oai(include_resolved=True, resolved_days=0))
    check("19 resolved_days=0 behaves as 1", r["resolved_days"] == 1 and r["total_resolved"] == 1, str(r))

    # 20. Resolved limit.
    await wipe(pool)
    for n in range(3):
        await seed(pool, metadata=ai(ITEMS[:1], resolved=[0]), created=10, updated=0.1 * (n + 1))
    r = j(await oai(include_resolved=True, limit=2))
    check("20 resolved list is limited", r["resolved_count"] == 2 and len(r["resolved"]) == 2
          and r["resolved_truncated"] is True and r["total_resolved"] == 3, str(r))

    # 20b. Resolved cap, huge resolved_days, and worst-case reply size.
    await wipe(pool)
    long_item = "x" * 300
    for n in range(40):
        await seed(pool, metadata=ai([long_item], resolved=[0],
                   resolutions={"0": {"at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), "reason": "r" * 300,
                                      "evidence_id": str(uuid.uuid4())}}), created=10, updated=0.1)
    for n in range(210):
        await seed(pool, metadata=ai([long_item]), created=20 + n)
    r = j(await oai(include_resolved=True, limit=200))
    check("20b resolved capped at 15", r["resolved_count"] == 15 and r["total_resolved"] == 40
          and r["resolved_truncated"] is True, str(r["resolved_count"]))
    size = len(await oai(include_resolved=True, limit=200, resolved_days=36500))
    check("20b largest reply under 100k chars", size < 100_000, str(size))
    await wipe(pool)
    await seed(pool, metadata=ai(["caf\u00e9 \u2014 call"]), created=5)
    raw = await oai()
    check("20b non-ASCII text is not escaped", "caf\u00e9" in raw and "\\u00e9" not in raw, raw[:200])
    for n in range(210):
        await seed(pool, metadata=ai([long_item]), created=20 + n)
    r = j(await oai(resolved_days=1000000))
    check("20b huge resolved_days is clamped", r["count"] == 50, str(r)[:200])

    # 21 and 22. Malformed action_items.
    await wipe(pool)
    bad_ai = [{"ai": {"action_items": "do it"}}, {"ai": {"action_items": 5}},
              {"ai": {"action_items": {"a": 1}}}, {"ai": {"action_items": None}},
              {"ai": {"action_items": []}}, {"other": 1}, {"ai": "text"}, {}]
    for n, md in enumerate(bad_ai):
        await seed(pool, metadata=md, created=50 + n)
    await seed(pool, null_metadata=True, created=60)
    good = await seed(pool, metadata=ai(ITEMS[:2]), created=70)
    r = j(await oai(include_resolved=True))
    check("21 malformed action_items are skipped", [key(i) for i in r["items"]] == [(good, 0), (good, 1)]
          and r["resolved"] == [], str(r))
    try:
        await pool.fetchval("SELECT count(*) FROM memories "
                            "WHERE jsonb_array_length(metadata->'ai'->'action_items') > 0")
        raised = False
    except asyncpg.PostgresError:
        raised = True
    check("22 negative control: the unguarded query raises", raised)

    # 23 and 24. Read-only. Fixture is the mixed set above plus resolved rows.
    await seed(pool, metadata=ai(ITEMS, resolved=[1], resolutions={"1": {"at": "2020-01-01T00:00:00+00:00"}}),
               created=80, updated=1, tags=["a"], source="test-b")
    await seed(pool, metadata=ai(ITEMS[:2], resolved=[0]), created=81, updated=2, tags=["a", "b"])
    has_events = await pool.fetchval("SELECT to_regclass('memory_events') IS NOT NULL")

    async def snapshot():
        row = await pool.fetchrow(
            "SELECT count(*) AS n, md5(string_agg(id::text || coalesce(metadata::text, '') || updated_at::text, ',' "
            "ORDER BY id)) AS h FROM memories")
        events = await pool.fetchval("SELECT count(*) FROM memory_events") if has_events else None
        return row["n"], row["h"], events

    before = await snapshot()
    for kw in ({}, {"order": "newest"}, {"include_resolved": True}, {"include_resolved": True, "resolved_days": 900},
               {"tags": ["a"]}, {"source": "test-b"}, {"limit": 1}, {"order": "bogus"}):
        await oai(**kw)
    after = await snapshot()
    check("23 the tool writes nothing", before[:2] == after[:2], f"{before} {after}")
    if has_events:
        check("24 the tool records no events", before[2] == after[2], f"{before[2]} {after[2]}")
    else:
        print("skip 24 no memory_events table in init.sql")


# ─── Key policy, one fresh interpreter per case ──────────────────────────

CHILD_LIST = """
import asyncio, json, server
print(json.dumps({"tools": sorted(t.name for t in asyncio.run(server.mcp.list_tools()))}))
"""

CHILD_POLICY = """
import asyncio, json, sys, types
import server
from fastmcp import Client
from fastmcp.exceptions import ToolError

server.auth_source_override.set("reader")
allowed = server._allowed_tools()
out = {"allowed": sorted(allowed) if allowed is not None else None}

async def via_client():
    async with Client(server.mcp) as c:
        names = [t.name for t in await c.list_tools()]
        try:
            await c.call_tool("open_action_items", {})
            err = None
        except Exception as e:
            err = str(e)
        return names, err

names, err = asyncio.run(via_client())
out["via"] = "client"
if "open_action_items" in names and "open_action_items" not in (allowed or set()):
    # The context variable did not carry into the in-memory session. Drive the
    # middleware directly instead.
    mw = server.KeyPolicyMiddleware()
    ctx = types.SimpleNamespace(message=types.SimpleNamespace(name="open_action_items", arguments={}))
    async def list_next(_):
        return [types.SimpleNamespace(name=n) for n in ("search_memory", "open_action_items")]
    async def call_next(_):
        return "reached the tool"
    names = [t.name for t in asyncio.run(mw.on_list_tools(ctx, list_next))]
    try:
        asyncio.run(mw.on_call_tool(ctx, call_next))
        err = None
    except ToolError as e:
        err = str(e)
    out["via"] = "middleware"
out["listed"] = "open_action_items" in names
out["err"] = err
print(json.dumps(out))
"""


def run_child(script: str, extra_env: dict) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(POLICY_PREFIXES) and k != "OPENAI_API_KEY"}
    env.update({"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none", "MCP_API_KEY": "k"})
    env.update(extra_env)
    return subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env, capture_output=True, text=True)


def last_json(p: subprocess.CompletedProcess) -> dict:
    return json.loads(p.stdout.strip().splitlines()[-1])


def key_policy_cases():
    p = run_child(CHILD_LIST, {})
    check("25 unrestricted key gets the tool", p.returncode == 0 and "open_action_items" in last_json(p)["tools"],
          p.stderr[-300:])

    reader = {"MCP_API_KEY_READER": "r", "MCP_KEY_TOOLS_READER": "search_memory"}
    p = run_child(CHILD_POLICY, reader)
    ok = p.returncode == 0
    out = last_json(p) if ok else {}
    check("26 allowlisted key without the tool cannot see or call it",
          ok and "open_action_items" not in (out["allowed"] or []) and out["listed"] is False
          and "may not call" in (out["err"] or ""), (p.stderr[-300:] + str(out)))

    p = run_child(CHILD_LIST, {**reader, "MCP_KEY_TOOLS_READER": "search_memory,open_action_items"})
    check("27 allowlisted key can name the tool", p.returncode == 0, p.stderr[-300:])
    p = run_child(CHILD_POLICY, {**reader, "MCP_KEY_TOOLS_READER": "search_memory,open_action_items"})
    out = last_json(p) if p.returncode == 0 else {}
    check("27 and it is in the allowed set", "open_action_items" in (out.get("allowed") or []), p.stderr[-300:])

    tagged = {**reader, "MCP_KEY_TAGS_READER": "project-x"}
    p = run_child(CHILD_LIST, {**tagged, "MCP_KEY_TOOLS_READER": "search_memory,open_action_items"})
    check("28 tag-limited key cannot list the tool", p.returncode != 0 and "may list only" in p.stderr,
          p.stderr[-300:])
    p = run_child(CHILD_POLICY, tagged)
    out = last_json(p) if p.returncode == 0 else {}
    check("28 tag-limited key without it starts and cannot use it",
          p.returncode == 0 and "open_action_items" not in (out.get("allowed") or []) and out.get("listed") is False,
          p.stderr[-300:])


# ─── Main ────────────────────────────────────────────────────────────────


def main() -> int:
    name, url = start_db()
    try:
        mod = load_server(url)  # before the event loop: server.py runs asyncio.run() at import

        async def boom(*a, **k):
            raise AssertionError("network or paid call attempted")

        async def go():
            pool = await asyncpg.create_pool(url, min_size=1, max_size=4)
            try:
                async with pool.acquire() as c:
                    await c.execute(open(os.path.join(REPO, "init.sql")).read())

                async def get_pool():
                    return pool

                mod.get_pool, mod.get_embedding, mod.extract_metadata = get_pool, boom, boom
                await run_cases(mod, pool)
            finally:
                await pool.close()

        try:
            asyncio.run(go())
        except Exception:
            traceback.print_exc()
            check("db cases ran to the end", False, "exception")
        key_policy_cases()
    finally:
        stop_db(name)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} of {len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
