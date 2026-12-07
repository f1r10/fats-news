# Replay-verified warm scans

The audited base is 4a0e92c148deac318d2a5be24b5fb2c97b273525. The uploaded historical
229-publisher catalog has SHA-256 8126ad61979a3e4fb8d20bc446c0c5784676801bd31214f59539207045f1bcf4.
Its journal records 130 publishers with confirmed articles, 99 without, 202 incomplete,
10,593 confirmed URL observations, 4,411 requests and 1,097,170,776 decoded bytes.
The archive lacks original HTTP responses and independent publication ground truth;
it is not an offline real-publisher fixture. No live publisher scans were used in this change.

## Offline acceptance

```sh
uv sync --locked --group dev
uv run pytest -q
uv run python tools/acceptance_live.py --offline --fixtures tests/fixtures/replay/synthetic-v1.json --output replay-results/current
```

CI runs the same harness against the audited commit in a detached worktree and against
the current source. JSON outputs are unique per run. Exact URL and timestamp are required;
training uses the first fixture day, with two separate held-out days. Active SITE-LEARN
plans are replayed, unavailable plans are reported as such (this is not a test of every
CLI fallback/partial plan). The gate checks new exact misses and false confirmations
against the audited revision and cached against uncached. Timings are local MockTransport
measurements, not live latency. Live validation retains the latest resume journal and
additionally records immutable run metadata and aggregate history, without article bodies.

## Operational controls

Conditional source snapshots are separate SQLite files adjacent to the relevant Brain
or SITE-LEARN database. Only learned routes, fresh robots checks, same-origin effective
URLs and compatible validators qualify. A 304 counts as an HTTP request and the saved
parse is re-filtered at the current clock. Snapshot retention is bounded to seven days
from the saved 200, 128 rows and 2 MiB per parsed representation. No stale rescue for
403/429 or transport errors. Use --no-learn or FAST_NEWS_DISABLE_SOURCE_CACHE=1 to
disable persistent source snapshot use. Existing article metadata cache is separate.

The optional FAST_NEWS_SPLIT_LEARNED_INVENTORY=1 experiment applies only to a narrow
ordinary Brain FAST route with a known separate inventory index and structured live
roots, no rolling expansion. It uses existing shared resource limits. It is OFF by
default: controlled latency improvement does not prove publisher-wide coverage, and
inventory drift may make a window incomplete. Deferred sources are unchecked, not
evidence of old articles. Do not infer quiet periods from unknown/incomplete results.

## Operator smoke evidence (2026-12-07)

The three-publisher deep learning run saved zero active and two partial plans (both BBC). BBC's 36-source soft limit was reached after checking advertised roots; its observed news indexes had no dated leaves in source memory. Three consecutive 24-hour scans returned the same 30 URL/timestamp pairs and each sent 44 requests, ~13 MB decoded; no cache hits. The first reference contained 37 and 66 confirmed URLs for 24/72 hours, with observed replay recall 78.38% and 59.09%. These are incomplete references, not true publisher recall. The deep-only bounded news-index-child reserve addresses the scheduling shape without changing hard limits. Synthetic tests check the cap and fairness; fresh live outcomes remain unmeasured. Masrawy replay hit HTTP 429 and stopped subsequent windows; do not retry while restricted. Gazeta's RSS yielded three rejected out-of-scope items and zero accepted recent articles; raw responses are unavailable, so the rejection cause is not conclusively established. No origin-policy weakening.
