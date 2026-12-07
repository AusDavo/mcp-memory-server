# Retrieval eval

How well does `search_memory` find the right memory, and did a change make it
better or worse? This folder answers that with a fixed set of questions, each
with one correct note, and runs them against the server's real search code at
any git commit.

## Why it exists

The first version of this eval ran on my own memory store (about 1,700 memories
and 53 questions). It chose the embedding model, and it caught a regression I
had already shipped: commit `514d403` made search properly hybrid by OR-ing the
query terms into a keyword list and fusing it with the vector list (reciprocal
rank fusion). Memories that merely shared common words then outvoted the best
vector match, and paraphrase MRR@10 under nomic-embed-text fell from 0.831 to
0.709. Commits `b0e0095` and `e9bb986` gated the keyword list to strong matches.

My own memories are private, so that run can't be published. This one uses an
invented corpus with the same shape, so anyone can rerun it.

## What's in it

- `data/corpus.jsonl`: 114 invented memories. They're notes a fictional person
  might keep while running a home server and the IT for a small bike shop:
  backups, DNS, Home Assistant, the shop's POS and website, decisions, a few
  household notes. The set has the things that make a real store hard: topic
  clusters, dated chains where a later note settles an earlier one,
  near-duplicates and long runbooks. Hostnames are `.home.arpa` and `.example`,
  and addresses come from the documentation ranges.
- `data/queries.json`: 65 questions. 45 are paraphrases, worded the way a person
  asks rather than the way the note was written. 20 carry an exact identifier
  (an env var, error code, IP address or hostname).
- `build_dataset.py`: the source of both files. Edit it, not the JSON.
- `run.py`: the eval. `report.md` is its output.

## How it scores

A hit is the target note or a near-verbatim copy of it (word 5-shingle Jaccard
≥ 0.8). That's judged on text, so no model's own vectors decide what counts as
correct. The report gives R@1, R@5, R@10 and MRR@10 overall and per query kind,
plus every query's rank.

There are two measurements:

1. **Embedding models, vector-only.** Exact cosine over the whole corpus, which
   isolates the embedding model from the keyword half of search.
2. **`search_memory` as shipped.** The corpus goes into a throwaway Postgres +
   pgvector container. Then `server.py` is loaded at each `--rev` and its own
   `search_memory` runs every question. Only the embedding call is replaced,
   with cached vectors. The thing measured is the SQL the server actually ran
   at that commit, not a reimplementation of it.

## Results (nomic-embed-text v1.5)

| `search_memory` at commit | All MRR@10 | Paraphrase MRR@10 | Identifier MRR@10 |
|---|---|---|---|
| `0a9e945` before hybrid search | 0.905 | 0.863 | 1.000 |
| `514d403` OR keyword list + RRF | 0.814 | **0.743** | 0.975 |
| `b0e0095` keyword list gated to strong matches | 0.905 | 0.863 | 1.000 |
| `e9bb986` all-terms matches must be in the vector top 10 | 0.905 | 0.863 | 1.000 |
| `cc6875c` current | 0.905 | 0.863 | 1.000 |

The invented corpus reproduces the regression: the paraphrase drop at
`514d403` (0.863 to 0.743) is about the size of the one on the real store, and
the fix restores it. Full tables are in [report.md](report.md).

## What this set doesn't show

- **The pre-hybrid version ties the fix here.** Before `514d403`, keyword
  scoring only re-ranked the vector top 30. On the real store, exact
  identifiers outside that window could never surface. With 114 notes, the top
  30 is a quarter of the corpus, so that weakness doesn't appear. A larger
  corpus would show it.
- **`e9bb986` changes nothing here.** It stops very long memories getting in on
  an all-terms match alone, and the real case was an 8 KB note. The runbooks in
  this set aren't long enough to trigger it.
- **It's small.** One question moves overall R@k by about 0.015. Treat
  differences of one or two questions as noise.
- **One model by default.** Section 1 accepts any `--model` Ollama serves. The
  real-store run compared four. This report only has nomic-embed-text, the
  model the server uses.

## Running it

You need Docker (for the throwaway database) and an Ollama with the embedding
models pulled. From the repo root:

```bash
pip install -r requirements.txt
python eval/run.py --ollama http://127.0.0.1:11434 \
    --model nomic-embed-text:v1.5 \
    --rev 0a9e945 --rev 514d403 --rev b0e0095 --rev e9bb986 --rev HEAD
```

The first `--model` is the one search uses. Vectors are cached in
`eval/vectors/` (gitignored), keyed by model and text, so reruns only embed
what changed. The database container is removed when the run ends. Two runs
of the command above gave identical reports.

To test a change to search, commit it and add its revision with `--rev`.
