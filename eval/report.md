# Retrieval eval report

Generated 2026-12-07 by `eval/run.py`. Synthetic corpus: 114 memories, 65 queries (45 paraphrase, 20 identifier). One query moves R@k by 0.015 overall.

## 1. Embedding models, vector-only (exact cosine)

### Vector-only: all queries (n=65)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| nomic-embed-text:v1.5 | 0.78 | 0.97 | 0.97 | 0.864 |

### Vector-only: paraphrase queries (n=45)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| nomic-embed-text:v1.5 | 0.78 | 0.98 | 0.98 | 0.863 |

### Vector-only: identifier queries (n=20)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| nomic-embed-text:v1.5 | 0.80 | 0.95 | 0.95 | 0.867 |

## 2. `search_memory` as shipped, by commit (embeddings: nomic-embed-text:v1.5, limit 10)

### Search: all queries (n=65)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| vector-only (nomic-embed-text:v1.5) | 0.78 | 0.97 | 0.97 | 0.864 |
| `0a9e945 db: constrain WUD tag matching to the running major ` | 0.85 | 0.98 | 0.98 | 0.905 |
| `514d403 Make hybrid search actually hybrid: OR keyword list ` | 0.74 | 0.92 | 0.97 | 0.814 |
| `b0e0095 Gate hybrid search's keyword leg on strong matches` | 0.85 | 0.98 | 0.98 | 0.905 |
| `e9bb986 Only count all-terms keyword matches for vector top-` | 0.85 | 0.98 | 0.98 | 0.905 |
| `cc6875c Merge pull request #13 from AusDavo/key-policy-harde` | 0.85 | 0.98 | 0.98 | 0.905 |

### Search: paraphrase queries (n=45)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| vector-only (nomic-embed-text:v1.5) | 0.78 | 0.98 | 0.98 | 0.863 |
| `0a9e945 db: constrain WUD tag matching to the running major ` | 0.78 | 0.98 | 0.98 | 0.863 |
| `514d403 Make hybrid search actually hybrid: OR keyword list ` | 0.64 | 0.89 | 0.96 | 0.743 |
| `b0e0095 Gate hybrid search's keyword leg on strong matches` | 0.78 | 0.98 | 0.98 | 0.863 |
| `e9bb986 Only count all-terms keyword matches for vector top-` | 0.78 | 0.98 | 0.98 | 0.863 |
| `cc6875c Merge pull request #13 from AusDavo/key-policy-harde` | 0.78 | 0.98 | 0.98 | 0.863 |

### Search: identifier queries (n=20)

| | R@1 | R@5 | R@10 | MRR@10 |
|---|---|---|---|---|
| vector-only (nomic-embed-text:v1.5) | 0.80 | 0.95 | 0.95 | 0.867 |
| `0a9e945 db: constrain WUD tag matching to the running major ` | 1.00 | 1.00 | 1.00 | 1.000 |
| `514d403 Make hybrid search actually hybrid: OR keyword list ` | 0.95 | 1.00 | 1.00 | 0.975 |
| `b0e0095 Gate hybrid search's keyword leg on strong matches` | 1.00 | 1.00 | 1.00 | 1.000 |
| `e9bb986 Only count all-terms keyword matches for vector top-` | 1.00 | 1.00 | 1.00 | 1.000 |
| `cc6875c Merge pull request #13 from AusDavo/key-policy-harde` | 1.00 | 1.00 | 1.00 | 1.000 |

## 3. Rank of the correct memory, per query

`-` means not in the top 10.

| # | kind | query | vector (nomic-embed-text:v1.5) | 0a9e945 | 514d403 | b0e0095 | e9bb986 | cc6875c |
|---|---|---|---|---|---|---|---|---|
| 0 | paraphrase | why did the nightly backups quietly stop working for almost three weeks? | 1 | 1 | 2 | 1 | 1 | 1 |
| 1 | paraphrase | what did I change so a failed backup can't go unnoticed again? | 1 | 1 | 2 | 1 | 1 | 1 |
| 2 | paraphrase | when did I last practise restoring from backup and how long did it take? | 1 | 1 | 1 | 1 | 1 | 1 |
| 3 | paraphrase | how much does keeping backups off-site cost each month? | 1 | 1 | 1 | 1 | 1 | 1 |
| 4 | paraphrase | which drive in the NAS was failing and when was it replaced? | 1 | 1 | 2 | 1 | 1 | 1 |
| 5 | paraphrase | how is the shop's product list and customer data backed up? | 1 | 1 | 1 | 1 | 1 | 1 |
| 6 | paraphrase | why did the backup repository keep growing even after pruning? | 1 | 1 | 1 | 1 | 1 | 1 |
| 7 | paraphrase | what took the internet down at home that February evening? | 1 | 1 | 2 | 1 | 1 | 1 |
| 8 | paraphrase | how did I make home name resolution survive a dead Raspberry Pi? | 1 | 1 | 1 | 1 | 1 | 1 |
| 9 | paraphrase | which networks at home are allowed to talk to which? | 4 | 4 | 7 | 4 | 4 | 4 |
| 10 | paraphrase | why shouldn't the shop router be updated while the shop is open? | 1 | 1 | 1 | 1 | 1 | 1 |
| 11 | paraphrase | why were big uploads from the shop hanging while small ones worked? | 1 | 1 | 1 | 1 | 1 | 1 |
| 12 | paraphrase | what closes the garage if someone forgets it at night? | 1 | 1 | 1 | 1 | 1 | 1 |
| 13 | paraphrase | when does the water heater run during the day? | 2 | 2 | 1 | 2 | 2 | 2 |
| 14 | paraphrase | why did the tank go cold after a smart home update in June? | 1 | 1 | 1 | 1 | 1 | 1 |
| 15 | paraphrase | how did I fix the poor range of the wireless sensor network? | 2 | 2 | 3 | 2 | 2 | 2 |
| 16 | paraphrase | what happens with the children's bedroom lights in the evening? | 1 | 1 | 1 | 1 | 1 | 1 |
| 17 | paraphrase | how do I upgrade the file sync server across two major versions? | 1 | 1 | 1 | 1 | 1 | 1 |
| 18 | paraphrase | why weren't the cloud server's scheduled tasks running? | 1 | 1 | - | 1 | 1 | 1 |
| 19 | paraphrase | which database version are we staying on for the document archive, and why? | 1 | 1 | 9 | 1 | 1 | 1 |
| 20 | paraphrase | how do credit notes from the parts supplier get sorted? | 1 | 1 | 1 | 1 | 1 | 1 |
| 21 | paraphrase | how does the media server use the graphics chip for video? | 1 | 1 | 1 | 1 | 1 | 1 |
| 22 | paraphrase | what do I need besides the dump to bring back the code host on new hardware? | 2 | 2 | 1 | 2 | 2 | 2 |
| 23 | paraphrase | why did the shop computer's alerts go off every night? | 1 | 1 | 1 | 1 | 1 | 1 |
| 24 | paraphrase | how hot does the home server get and what brought it down? | 4 | 4 | - | 4 | 4 | 4 |
| 25 | paraphrase | what happens at the counter if the internet goes down? | - | - | 5 | - | - | - |
| 26 | paraphrase | why does the receipt paper keep jamming? | 1 | 1 | 1 | 1 | 1 | 1 |
| 27 | paraphrase | why did the website sell bikes that were already sold in store? | 1 | 1 | 1 | 1 | 1 | 1 |
| 28 | paraphrase | how did I stop the order emails going to junk? | 1 | 1 | 1 | 1 | 1 | 1 |
| 29 | paraphrase | what's the process when an employee leaves the shop? | 1 | 1 | 9 | 1 | 1 | 1 |
| 30 | paraphrase | why couldn't customers pay by card for a few minutes one Saturday in April? | 2 | 2 | 2 | 2 | 2 | 2 |
| 31 | paraphrase | what are the rules for charging electric bike batteries in the workshop? | 1 | 1 | 1 | 1 | 1 | 1 |
| 32 | paraphrase | why didn't we use the supplier's live stock lookup on the site? | 2 | 2 | 5 | 2 | 2 | 2 |
| 33 | paraphrase | why don't I run a container orchestrator at home? | 1 | 1 | 1 | 1 | 1 | 1 |
| 34 | paraphrase | what should I keep on-site at the shop versus hosted? | 1 | 1 | 1 | 1 | 1 | 1 |
| 35 | paraphrase | when is the car due for its next service and what did the mechanic flag? | 1 | 1 | 1 | 1 | 1 | 1 |
| 36 | paraphrase | what lentil recipe do the kids like? | 1 | 1 | 1 | 1 | 1 | 1 |
| 37 | paraphrase | how much did the power bill drop after changing the water heating? | 1 | 1 | 1 | 1 | 1 | 1 |
| 38 | paraphrase | what's the order to bring services back after rebuilding the home server? | 3 | 3 | 1 | 3 | 3 | 3 |
| 39 | paraphrase | what went wrong across home and shop IT last year? | 1 | 1 | 1 | 1 | 1 | 1 |
| 40 | paraphrase | did we ever switch the stock sync to the POS company's own integration? | 2 | 2 | 3 | 2 | 2 | 2 |
| 41 | paraphrase | did the document archive end up moving to the newer database? | 1 | 1 | 4 | 1 | 1 | 1 |
| 42 | paraphrase | what was the water heater schedule before the solar change? | 1 | 1 | 1 | 1 | 1 | 1 |
| 43 | paraphrase | why did the phone app fail to reach the smart home server on the home Wi-Fi? | 1 | 1 | 4 | 1 | 1 | 1 |
| 44 | paraphrase | why did checkout fail during the post-Christmas sale? | 1 | 1 | 1 | 1 | 1 | 1 |
| 45 | identifier | BORG_PASSCOMMAND | 2 | 1 | 2 | 1 | 1 | 1 |
| 46 | identifier | PHP_MEMORY_LIMIT nextcloud | 1 | 1 | 1 | 1 | 1 | 1 |
| 47 | identifier | paperless-redis OOM | 1 | 1 | 1 | 1 | 1 | 1 |
| 48 | identifier | ha-garage-door-close automation | 1 | 1 | 1 | 1 | 1 | 1 |
| 49 | identifier | NET::ERR_CERT_DATE_INVALID grafana | 1 | 1 | 1 | 1 | 1 | 1 |
| 50 | identifier | scanner error 0x80070005 | 1 | 1 | 1 | 1 | 1 | 1 |
| 51 | identifier | sdb3 read-only | 1 | 1 | 1 | 1 | 1 | 1 |
| 52 | identifier | exit code 137 jellyfin | 1 | 1 | 1 | 1 | 1 | 1 |
| 53 | identifier | ERR_NAME_NOT_RESOLVED ha.home.arpa | 1 | 1 | 1 | 1 | 1 | 1 |
| 54 | identifier | 198.51.100.40 | 2 | 1 | 1 | 1 | 1 | 1 |
| 55 | identifier | DiskWillFillIn24h | 1 | 1 | 1 | 1 | 1 | 1 |
| 56 | identifier | renderD128 | 1 | 1 | 1 | 1 | 1 | 1 |
| 57 | identifier | pos-sync.northgate-cycles.example | 1 | 1 | 1 | 1 | 1 | 1 |
| 58 | identifier | 51820/udp | 3 | 1 | 1 | 1 | 1 | 1 |
| 59 | identifier | zigbee2mqtt coordinator USB | 1 | 1 | 1 | 1 | 1 | 1 |
| 60 | identifier | app.ini SECRET_KEY | 1 | 1 | 1 | 1 | 1 | 1 |
| 61 | identifier | maxmemory-policy | 1 | 1 | 1 | 1 | 1 | 1 |
| 62 | identifier | PHP_UPLOAD_LIMIT | 1 | 1 | 1 | 1 | 1 | 1 |
| 63 | identifier | borg break-lock | 1 | 1 | 1 | 1 | 1 | 1 |
| 64 | identifier | 192.0.2.53 | - | 1 | 1 | 1 | 1 | 1 |
