# Sovereign Research Terminal review

19 December 2026 · Working tree at `0a20058` · Application paths below are relative to `Newmultibagger-main/`.

**Fix the snapshot writer and transaction boundary first.** A mixed-date batch can change when a stock appears in historical queries. A failed refresh can also remove the last good result. Both failures reproduced in temporary databases. Historical results and model training sets derived from affected rows need reconciliation before reuse.

## 1. Preserve the dates that were known at each decision

**Evidence.** In [the snapshot writer](../Newmultibagger-main/db/repository.py#L254), lines 261–287 read the first date and apply it to every row. The writer commits to `fundamentals_pit` at line 339, then runs the auditor at line 358. The secondary store also receives the shared date at line 388.

In an isolated two-row batch, 1 July and 30 September both became 1 July. The auditor logged a dropped row, yet both rows remained in the primary history. The existing [snapshot test](../Newmultibagger-main/tests/test_phase67_pit.py#L228) passes a single row and substitutes a pass-through sanitizer.

**Local impact.** On the read-only runtime database, 984 current rows matched history by symbol, update time to the second, price and score. They spanned 16 current dates and one historical date. **305 of 984 dates differed (31.0%).** The query establishes a mismatch. It cannot reconstruct the correct publication date or prove which writer created every row.

```sql
SELECT COUNT(*) AS matched,
       SUM(m.as_of_date <> p.as_of_date) AS mismatched,
       COUNT(DISTINCT m.as_of_date) AS current_dates,
       COUNT(DISTINCT p.as_of_date) AS history_dates
FROM multibaggers AS m
JOIN fundamentals_pit AS p
  ON m.symbol = p.symbol
 AND datetime(m.updated_at) = datetime(p.source_updated_at)
 AND m.score = p.score AND m.price = p.price;
```

**Change.** Separate batch capture time, source period, and earliest known availability. Validate each row before either write. Preserve the batch ID for complete-scan views. Update [historical reads](../Newmultibagger-main/db/repository.py#L478) at the same time. They currently select one global maximum date, which would drop symbols with older valid observations once per-row dates are preserved. For an as-of query, take the latest eligible row per symbol in the applicable universe.

**Acceptance test.** Reverse the input order and assert identical history. A July query must exclude September-only information. A rejected row must appear in neither store. Rebuild affected history into a separate copy from dated source records, compare results, and flag unresolved dates. Never infer a historical publication date from the latest quote.

## 2. Keep the previous scan when a write fails

[save_multibaggers](../Newmultibagger-main/db/repository.py#L1001) commits deletes at line 1014 before the append. Score history and penalties follow. The historical snapshot runs separately at line 1064. Injecting an append failure after seeding one previous row left **zero** rows for that symbol.

Use one explicit transaction for the current picks, history, penalties and primary snapshot. Use a transaction-aware connection or parameterized batch writes. Record pending secondary-store work in the same transaction and retry it by batch ID. Test both partial and full replacement. Force failures after deletion and during history insertion, then verify that the previous state survives and retries create no duplicates.

## 3. Give the quarterly portfolio report a consistent time window

This finding applies to [portfolio_backtest.py](../Newmultibagger-main/backtest/portfolio_backtest.py#L174). The project has other backtest engines.

- Lines 220–247 rank every observation in a quarter and use quarter start for exits and the benchmark. In a synthetic quarter, the same symbol occupied both slots and late-September observations used 1 July as the time anchor. Replaying only the ranking step on local data produced **7, 11 and 10 distinct symbols** in the respective top 20 for 2026 Q2, Q3 and Q4.
- Lines 105–171 query `pit_data` for price metrics. Local `runtime/pit_store.db` contained zero such rows. Its `price_history` table contained 152,284 closes for 1,814 symbols from 9 June through 6 October 2026. This range cannot supply a six-month return. The default four-quarter minimum also exceeds the three local quarters, so the default run should skip.
- Lines 281–285 substitute zero for an absent benchmark. A synthetic 10% portfolio return with no benchmark produced 10% excess return.

Choose one decision timestamp per rebalance, select one eligible observation per symbol, and align entry, exit and benchmark windows. Reuse the [adjusted close loader](../Newmultibagger-main/modules/data_layer/price_history.py#L50) and the bounded matching pattern in [target engineering](../Newmultibagger-main/modules/target_engineering.py#L33). Require a tradable entry after information becomes available. Report selected, priced and benchmark-matched counts. Leave unmatched excess returns null. Test duplicate observations, a late filing, a split, a missing benchmark and an immature horizon.

The separate [picks script](../Newmultibagger-main/scripts/internal/backtest_picks.py#L7) selects today's CSV leaders and then charts the prior year. Label it as trailing performance of current picks or start forward evaluation from a timestamped selection.

## 4. Make scan completion observable and cache scores by regime

[POST /api/scan](../Newmultibagger-main/app_routes/system.py#L167) acknowledges dispatch. The [task bus](../Newmultibagger-main/worker/task_bus.py#L22) defaults to an in-process asyncio queue. Only tests explicitly start its consumer in the tracked application code. Dispatching the same callable twice returned the same ID and queued two items. [The full scan](../Newmultibagger-main/worker/tasks.py#L133) also submits a Celery group and waits inside the task, even when invoked locally. Its exception handler returns an error dictionary.

Use unique job IDs, expose queued/running/completed/failed state, and start and stop the local consumer with the app. Give local mode a bounded executor that works without a broker. In Celery mode use a completion callback to aggregate the group and propagate failures. Exercise the real route through persistence with two fake symbols and a simulated failure. Verify a missing consumer cannot silently leave the job looking successful.

[The score cache](../Newmultibagger-main/worker/redis_cache.py#L76) keys by symbol for up to one hour. [Scoring](../Newmultibagger-main/worker/tasks.py#L76) also depends on market regime. In the in-memory fallback a BEAR request returned a cached BULL score. Include normalized regime, snapshot ID and scoring version in the key. Test a regime change, a changed input snapshot and a repeated identical request.

## 5. Apply one freshness policy from storage to the dashboard

The working copy of [data_freshness.py](../Newmultibagger-main/modules/data_layer/data_freshness.py#L193) classified 1 January 2099 as fresh. The universe calculation at line 387 counts only the latest date. That snapshot contains 1,038 symbols, compared with 2,023 distinct symbols across history. The historical total is not a measure of the active universe.

The backend helper at lines 32 and 212 uses 30 days for blocking a BUY label. [The UI](../Newmultibagger-main/web-ui/src/lib/api.ts#L101) uses five days for explicit BUY ratings and bypasses that check for a score-derived BUY. Return one server-computed eligibility flag and reason. Distinguish missing, malformed, future and stale dates, and measure coverage against the versioned active list. Test both explicit and derived labels at date boundaries. Also let [the dashboard](../Newmultibagger-main/web-ui/src/App.tsx#L55) display successful stock data when only the regime request fails, with a separate timestamp and warning.

## Evidence and limits

- Graphify's [existing root report](../graphify-out/GRAPH_REPORT.md) records 16,157 nodes, 31,629 edges and 990 communities, with an extraction token cost of 0 input and 0 output. Its build at `3b646a2e` is one commit behind and uses older identifiers that can collide. No graph rebuild was performed.
- A Graphify traversal located scanning, scoring, persistence, backtesting and UI entry points. Filtering extracted call edges to tracked application files and excluding test callers and same-file calls yielded 22 distinct caller files for `db/repository.py` and 20 for `modules/scoring/ml_score.py`. These are prioritization signals. CodeGraph and current source supplied the implementation evidence.
- Read-only SQL measured the local runtime databases. Disposable copies of application code and synthetic fixtures isolated failure probes from the workspace. Existing local edits to freshness and the picks script were included.
- **33 focused Python tests and all 12 frontend tests passed.** The Python selection covered external imports, enrichment, freshness scoring, ML training regressions, reproducibility, snapshot persistence, task dispatch and point-in-time gates. The test interpreter warned about unrecognized timeout settings, dependency versions and an aging registry. The frontend warned about local storage configuration. The full backend suite, live feeds, deployed workers and Redis were outside this review.
