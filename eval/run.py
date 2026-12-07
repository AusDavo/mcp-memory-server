#!/usr/bin/env python3
"""Retrieval eval for mcp-memory-server.

Two measurements over the synthetic corpus in eval/data:

1. Vector-only: each embedding model ranks the whole corpus by exact cosine.
   This isolates embedding quality from the keyword half of search.
2. Search as shipped: the corpus goes into a disposable Postgres + pgvector,
   and server.py's own search_memory runs every query, at each git revision
   given. Only the embedding call is replaced (by cached vectors), so what is
   measured is the SQL the server actually ran at that commit.

A hit is the target note or a near-verbatim copy of it (word 5-shingle
Jaccard >= 0.8), judged on text so no model's vectors decide what counts.

Usage (from the repo root):
    python eval/run.py --ollama http://127.0.0.1:11434 \
        --model nomic-embed-text --rev 514d403^ --rev 514d403 --rev HEAD

Needs Docker (for the throwaway database) and an Ollama with the models
pulled. Writes eval/report.md; vectors are cached in eval/vectors/.
"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

# Asymmetric models want task prefixes; without them results degrade quietly.
PREFIXES = {
    "nomic-embed-text": ("search_document: ", "search_query: "),
    "qwen3-embedding:0.6b": ("", "Instruct: Given a search query, retrieve memory notes that answer it\nQuery: "),
}


# ─── Data ────────────────────────────────────────────────────────────────


def load_data():
    corpus = [json.loads(l) for l in open(os.path.join(HERE, "data", "corpus.jsonl"))]
    queries = json.load(open(os.path.join(HERE, "data", "queries.json")))
    return corpus, queries


def shingles(text, k=5):
    w = re.findall(r"\w+", text.lower())
    return {tuple(w[i:i + k]) for i in range(max(1, len(w) - k + 1))}


def acceptable(corpus, queries):
    """Per query: the target plus any near-verbatim duplicate of it."""
    sh = {c["id"]: shingles(c["content"]) for c in corpus}
    out = []
    for q in queries:
        t = sh[q["target"]]
        out.append({i for i, s in sh.items() if i == q["target"] or len(t & s) / (len(t | s) or 1) >= 0.8})
    return out


# ─── Embeddings ──────────────────────────────────────────────────────────


def embed_all(ollama, model, corpus, queries):
    """Return ({doc_id: vec}, [query vec]). Cached by model + prefixed text."""
    doc_p, q_p = PREFIXES.get(model) or PREFIXES.get(model.split(":")[0], ("", ""))
    items = [(c["id"], doc_p + c["content"]) for c in corpus] + [(f"q{i}", q_p + q["q"]) for i, q in enumerate(queries)]
    os.makedirs(os.path.join(HERE, "vectors"), exist_ok=True)
    path = os.path.join(HERE, "vectors", model.replace(":", "_").replace("/", "_") + ".jsonl")
    cache = {}
    if os.path.exists(path):
        cache = {r["h"]: r["vec"] for r in (json.loads(l) for l in open(path) if l.strip())}
    out = {}
    with open(path, "a") as f:
        for n, (key, text) in enumerate(items, 1):
            h = hashlib.sha256(text.encode()).hexdigest()[:16]
            if h not in cache:
                body = json.dumps({"model": model, "input": text}).encode()
                req = urllib.request.Request(ollama.rstrip("/") + "/api/embed", data=body,
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=600) as r:
                    cache[h] = json.load(r)["embeddings"][0]
                f.write(json.dumps({"h": h, "vec": cache[h]}) + "\n")
                if n % 25 == 0:
                    print(f"  {model}: {n}/{len(items)} embedded", flush=True)
            out[key] = cache[h]
    return {c["id"]: out[c["id"]] for c in corpus}, [out[f"q{i}"] for i in range(len(queries))]


def unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def vector_ranks(docs, qvecs, accept):
    ids = list(docs)
    mat = [unit(docs[i]) for i in ids]
    ranks = []
    for qv, ok in zip(qvecs, accept):
        qv = unit(qv)
        order = sorted(range(len(ids)), key=lambda j: -sum(a * b for a, b in zip(qv, mat[j])))
        ranks.append(next((r for r, j in enumerate(order, 1) if ids[j] in ok), None))
    return ranks


# ─── Disposable database ─────────────────────────────────────────────────


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_db():
    port, name = free_port(), f"memeval-{os.getpid()}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=eval",
                    "-e", "POSTGRES_DB=memeval", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg17"],
                   check=True, stdout=subprocess.DEVNULL)
    url = f"postgresql://postgres:eval@127.0.0.1:{port}/memeval"
    for _ in range(60):
        r = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", "memeval"],
                           capture_output=True)
        if r.returncode == 0:
            time.sleep(1)
            return name, url
        time.sleep(1)
    raise RuntimeError("database did not start")


async def load_db(pool, corpus, docs, dims):
    schema = open(os.path.join(REPO, "init.sql")).read().replace("vector(1536)", f"vector({dims})")
    async with pool.acquire() as c:
        await c.execute(schema)
        await c.executemany(
            "INSERT INTO memories (id, content, embedding, source) VALUES ($1, $2, $3::vector, 'eval')",
            [(uuid.uuid5(uuid.NAMESPACE_URL, m["id"]), m["content"], str(docs[m["id"]])) for m in corpus])


# ─── server.py at a revision ─────────────────────────────────────────────


def load_server(rev, database_url):
    src = subprocess.run(["git", "-C", REPO, "show", f"{rev}:server.py"], check=True,
                         capture_output=True, text=True).stdout
    label = subprocess.run(["git", "-C", REPO, "log", "-1", "--format=%h %s", rev], check=True,
                           capture_output=True, text=True).stdout.strip()
    os.environ["DATABASE_URL"] = database_url
    os.environ.setdefault("MCP_API_KEY", "eval-only")
    # Old revisions require this at import; search never calls OpenAI here.
    os.environ.setdefault("OPENAI_API_KEY", "unused-by-eval")
    tmp = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
    tmp.write(src)
    tmp.close()
    spec = importlib.util.spec_from_file_location(f"server_{abs(hash(rev))}", tmp.name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.unlink(tmp.name)
    fn = mod.search_memory
    fn = getattr(fn, "fn", fn)  # some FastMCP versions wrap the tool
    # Later revisions return (vector, truncated) from get_embedding.
    returns_tuple = "embedding, _ = await get_embedding" in src
    return mod, fn, label, returns_tuple


async def search_ranks(server, pool, queries, qvecs, accept, key_of):
    mod, search, label, returns_tuple = server
    current = {}

    async def fake_embedding(text, *a, **k):
        v = current["vec"]
        return (v, False) if returns_tuple else v

    async def fake_pool():
        return pool

    mod.get_embedding, mod.get_pool = fake_embedding, fake_pool
    ranks = []
    for q, qv, ok in zip(queries, qvecs, accept):
        current["vec"] = qv
        res = json.loads(await search(q["q"], limit=10))["results"]
        ranks.append(next((r for r, x in enumerate(res, 1) if key_of[x["id"]] in ok), None))
    return label, ranks


# ─── Report ──────────────────────────────────────────────────────────────


def metrics(rs):
    n = len(rs)
    at = lambda k: sum(1 for r in rs if r and r <= k) / n
    return at(1), at(5), at(10), sum(1 / r for r in rs if r and r <= 10) / n


def table(title, rows, queries):
    out = []
    for label, sel in [("All", lambda q: True), ("Paraphrase", lambda q: q["kind"] == "paraphrase"),
                       ("Identifier", lambda q: q["kind"] == "identifier")]:
        idx = [i for i, q in enumerate(queries) if sel(q)]
        out += [f"### {title}: {label.lower()} queries (n={len(idx)})", "",
                "| | R@1 | R@5 | R@10 | MRR@10 |", "|---|---|---|---|---|"]
        for name, rs in rows:
            r1, r5, r10, mrr = metrics([rs[i] for i in idx])
            out.append(f"| {name} | {r1:.2f} | {r5:.2f} | {r10:.2f} | {mrr:.3f} |")
        out.append("")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ollama", default="http://127.0.0.1:11434")
    ap.add_argument("--model", action="append", help="embedding model(s); the first is used for search")
    ap.add_argument("--rev", action="append", help="git revision(s) of server.py to run search with")
    args = ap.parse_args()
    models = args.model or ["nomic-embed-text"]
    revs = args.rev or ["HEAD"]

    corpus, queries = load_data()
    accept = acceptable(corpus, queries)
    print(f"{len(corpus)} memories, {len(queries)} queries")

    vecs, vrows = {}, []
    for m in models:
        print(f"embedding with {m}")
        vecs[m] = embed_all(args.ollama, m, corpus, queries)
        vrows.append((m, vector_ranks(*vecs[m], accept)))

    docs, qvecs = vecs[models[0]]
    key_of = {str(uuid.uuid5(uuid.NAMESPACE_URL, c["id"])): c["id"] for c in corpus}
    name, url = start_db()
    try:
        import asyncpg

        # Import every revision before the event loop starts: newer ones run
        # asyncio.run() at import time to validate their key policy.
        servers = [load_server(rev, url) for rev in revs]

        async def go():
            pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
            await load_db(pool, corpus, docs, len(next(iter(docs.values()))))
            rows = []
            for server in servers:
                label, ranks = await search_ranks(server, pool, queries, qvecs, accept, key_of)
                rows.append((f"`{label[:60]}`", ranks))
                print(f"  searched with {label}")
            await pool.close()
            return rows

        srows = asyncio.run(go())
    finally:
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    n_id = sum(q["kind"] == "identifier" for q in queries)
    lines = ["# Retrieval eval report", "",
             f"Generated {time.strftime('%Y-%m-%d')} by `eval/run.py`. Synthetic corpus: {len(corpus)} memories, "
             f"{len(queries)} queries ({len(queries) - n_id} paraphrase, {n_id} identifier). "
             f"One query moves R@k by {1 / len(queries):.3f} overall.", "",
             "## 1. Embedding models, vector-only (exact cosine)", ""]
    lines += table("Vector-only", vrows, queries)
    lines += [f"## 2. `search_memory` as shipped, by commit (embeddings: {models[0]}, limit 10)", ""]
    lines += table("Search", [(f"vector-only ({models[0]})", vrows[0][1])] + srows, queries)
    heads = [f"vector ({models[0]})"] + [lbl.split(" ")[0].strip("`") for lbl, _ in srows]
    lines += ["## 3. Rank of the correct memory, per query", "",
              "`-` means not in the top 10.", "",
              "| # | kind | query | " + " | ".join(heads) + " |", "|---|---|---|" + "---|" * len(heads)]
    for i, q in enumerate(queries):
        cells = [vrows[0][1][i]] + [rs[i] for _, rs in srows]
        cells = [str(c) if c and c <= 10 else "-" for c in cells]
        lines.append(f"| {i} | {q['kind']} | {q['q']} | " + " | ".join(cells) + " |")
    open(os.path.join(HERE, "report.md"), "w").write("\n".join(lines) + "\n")
    print("wrote eval/report.md")


if __name__ == "__main__":
    sys.exit(main())
