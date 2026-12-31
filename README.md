# DataGuard

A local data reliability console for an e-commerce orders pipeline. Inject a real data fault, trace its impact on revenue, inspect a scoped SQL repair, validate it on a copy of the database and approve recovery. Return later to review the incident evidence and audit history.

[Desktop recovery walkthrough · 1440 × 900](evidence/desktop.png) · [Mobile overview · 390 × 844](evidence/mobile.png)

![DataGuard sandbox validation and approval](evidence/desktop.png)

## Run locally

Use Python 3.9 or newer with SQLite support. Python 3.12 is recommended. The application uses the Python standard library and browser-native ES modules. No npm installation, API keys or external services are required to run it.

From the repository root, run

```sh
python3 app.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). Stop the server with Ctrl+C. Restart using the same database to revisit the investigation.

For an independent workspace or a different port, run

```sh
python3 -m dataguard --host 127.0.0.1 --port 8766 --db data/demo.db
```

The first launch initializes `data/dataguard.db` by default, with 150 orders across three batches and 16 healthy historical runs. Existing data is reused. Recheck monitoring to evaluate freshness against the current clock after returning to an older workspace.

## Try a complete recovery

1. **Establish the baseline.** On Overview, record gross verified GMV and the revision. Hover or focus a revenue history point to inspect its run, row count and revenue. Select a lineage node to examine sample data.
2. **Break the pipeline.** Choose **Schema drift** and press **Break Pipeline**. On a fresh seed, eight orders receive a legacy USD price field. Their staged cents become null and the verified order count falls from 150 to 142.
3. **Investigate.** Follow the incident from raw ingestion through validated orders to daily revenue, customer lifetime value and the finance KPI. Expand **Recorded evidence and source rows** to compare the legacy values with the failed contract. Review the k-NN prediction and its limitations.
4. **Test a wrong repair.** Select the deduplication template and run **Sandbox Dry-Run**. Verify that approval stays disabled and False Repairs Blocked increases. The staged rows, GMV and data revision should remain unchanged.
5. **Validate the correction.** Select **Normalize legacy USD prices**. Inspect the SQL and run the sandbox again. Compare the before and after GMV, target rows and post-checks. The staged row count should stay at 150 and projected GMV should recover to the baseline.
6. **Approve explicitly.** Press **Approve & Apply Fix**. Confirm that the revision advances, monitoring passes and the incident is resolved. Repeated approval must be refused.
7. **Revisit the evidence.** Reload the page, open the resolved incident and compare the stored receipt with the activity log. Inject schema drift again to repeat the workflow.

Changing a template, selecting an incident or mutating pipeline state clears approval. Run a fresh sandbox validation whenever the interface requests it. A conflict means the server could not authorize that receipt against current state.

### Other failure scenarios

| Fault | Fresh-seed effect | Recovery and residual risk |
| --- | --- | --- |
| Duplicate IDs | Five staged rows are replayed, inflating counts and revenue | Keep the earliest eligible copy and archive later copies after checking for conflicting order details. |
| Missing batch | An overdue delivery expects 50 rows and receives zero | Quarantine the missing expectation. The affected reporting day remains **incomplete** until genuine source data is reconciled. |
| Unusual revenue | A staged price becomes 9,999,900 cents | Archive and remove the out-of-range staged order. Reconcile the original order upstream. |
| Freshness | Select **+3 hours** to breach the 120-minute ingestion limit | Restore **Now** and recheck. An actual overdue feed requires a new delivery. No SQL repair is offered. |

### Recover overlapping duplicate and price faults

Use a freshly seeded workspace for this sequence. Record the initial GMV so you can reconcile the final result.

1. Inject **Duplicate IDs**, then **Unusual revenue** without repairing the duplicates. The first injection creates five extra rows. The second corrupts an earlier copy of an order that still has a correctly priced replay.
2. Open **Duplicate order IDs** and run the **Keep the earliest staged order** sandbox. Expect a blocked verdict explaining that retaining the invalid earliest copy could discard a valid replay. Approval stays disabled. The live orders, reporting tables and revision remain unchanged.
3. Open **Unusual order revenue**. Validate **Quarantine out-of-range prices**, review the affected row and approve the valid receipt. Inspect the archived price in **Data quality**. The correctly priced replay survives and the remaining duplicate incident stays open.
4. Return to **Duplicate order IDs** and run a new sandbox on the updated revision. Review the remaining four duplicate removals, then approve. Compare the 150 surviving orders and GMV with the original baseline. The seeded sequence should produce five archived rows, one blocked candidate and two approved recoveries.

The survivor check examines every staged copy of a targeted order. It refuses to retain an invalid earliest copy, discard conflicting valid order details or deduplicate across batches. When copies disagree, verify the upstream order before attempting another repair. A successful scoped repair can leave a separate existing incident open.

### Interpret incomplete reporting

When an open batch reaches its deadline with fewer rows than expected, reporting marks the UTC date of `expected_by` and the finance KPI **incomplete**. This applies to both zero and partial deliveries. The deadline accounts for the simulated clock offset. Verified revenue already received remains in the totals. A day without verified orders appears with zero orders and zero GMV.

Only zero-row deliveries qualify for missing-source quarantine. The repair changes the expectation to `quarantined_missing_source` and leaves raw and staged orders untouched. Partial deliveries remain open for upstream reconciliation.

After quarantine, all monitored checks can pass while `exec_finance_kpi.health_flag` remains `incomplete`. The global status, overview KPI, sandbox result and monitoring narrative communicate that distinction. Rechecking or reloading does not restore missing revenue. DataGuard refuses to synthesize source rows and has no automated upstream replay connector.

**Reset pipeline** replaces current source and staged orders, expected batches, quarantine data, check history and runtime settings with the seed configuration. Existing incidents and audit events are retained. Open incidents are closed without counting them as approved recoveries. Use a separate database if you need to preserve imported orders.

## Import local orders

Open **Data quality**, paste the following UTF-8 CSV or choose a local file, review it and select **Import CSV**.

```csv
order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at
DEMO-90001,CUS-900,SKU-208,2,1999,USD,paid,2026-01-15T10:30:00Z
```

This order adds $39.98 to USD GMV. Use a new order ID for subsequent imports. Try changing the ID to `=BAD` to inspect a row-level rejection before submitting a valid file.

- All eight named fields are required. Order IDs must be unique within the file and absent from existing raw and staged orders.
- Quantity must be an integer from 1 to 1,000. Unit price must be an integer from 1 to 500,000 cents. Timestamps require an ISO 8601 timezone.
- USD, EUR and GBP are accepted. Financial reporting includes eligible USD rows only. There is no foreign-exchange conversion.
- Formula-like values and column names are rejected. A rejected import rolls back the entire batch and records the rejection.
- The CSV limit is 512 KiB and 2,000 orders. The HTTP JSON body limit is 1 MiB. The server bounds the number and size of error messages.

To verify recovery after importing, record the new GMV and inject **Schema drift**. The injector selects up to eight eligible USD orders from one batch, preferring a batch with enough eligible rows. Each selected order must have one matching raw row and a unique staged ID for that order. This keeps the repair scope unambiguous even after a small import. Normalize the prices and compare the final GMV with the post-import baseline. With the example above and a fresh seed, expect 151 verified orders and the original GMV plus $39.98.

Use synthetic or non-sensitive data. Imported orders and incident evidence persist locally in plaintext SQLite storage.

## Architecture and repair safety

| Component | Responsibility |
| --- | --- |
| `dataguard/storage.py` | WAL-mode SQLite schema, seed generation, ingestion, fault injection, revisions and snapshots |
| `dataguard/monitoring.py` | Contract and statistical checks, lineage traversal, incident persistence and optional local narrative |
| `dataguard/ml_benchmark.py` | Offline nearest-neighbor inference and reproducible held-out evaluation |
| `dataguard/remediation.py` | Fixed SQL templates, target selection, shared reporting SQL, sandbox receipts and transactional approval |
| `dataguard/server.py` | Local HTTP API, request validation, operation serialization and reporting refresh |
| `dataguard/static/` | Zero-build HTML, CSS and JavaScript console |
| `dataguard/comparison.py` | Documentation-based workflow comparison and acceptance criteria |

The lineage graph connects `raw_orders_ingest` to `stg_orders_validated`, then branches into `mart_daily_revenue` and `mart_customer_ltv` before converging on `exec_finance_kpi`.

### Verified USD reporting

Storage rebuilds, HTTP reporting refreshes, sandbox simulations and approved repairs use the same reporting SQL. Daily revenue, customer lifetime value and the finance KPI draw from staged rows satisfying all three conditions.

```sql
schema_valid = 1
AND unit_price_cents IS NOT NULL
AND currency = 'USD'
```

Gross verified GMV sums `quantity * unit_price_cents` in integer cents. Total orders counts qualifying rows, active customers counts distinct customer IDs and average order value averages the qualifying row amounts. Daily and customer totals should each reconcile to the finance KPI. EUR and GBP orders remain available for inspection without contributing to USD totals.

**Verified** describes this reporting population. Duplicate rows and non-null price outliers can still inflate GMV until repaired. The reporting filter does not independently enforce quantity bounds, uniqueness, price bounds or payment status. Review the monitoring checks alongside financial totals. Gross GMV excludes no rows based on refunds or settlement status.

### Reporting upgrades

New databases start with `reporting_version` 4. On startup, an existing database with an earlier or missing reporting marker automatically rebuilds daily revenue, customer lifetime value and the finance KPI using the shared reporting SQL. This corrects previously cached healthy flags for overdue partial batches even when the latest monitoring revision is current.

The rebuild and version marker commit in one SQLite transaction. If either fails, startup stops and the previous reports and marker remain intact. Correct the underlying error and restart to retry. Once upgraded, initialization skips the migration on subsequent launches. The upgrade preserves the data revision, source and staged orders, batch expectations, incidents, evidence, receipts, checks, audit history and counters without reseeding.

### Monitoring contracts

Monitoring evaluates schema validity, integer quantities from **1 through 1,000 inclusive**, unique order IDs, expected deliveries, price bounds and freshness. A missing, non-integer or out-of-range quantity raises a critical `invalid_quantity` incident. Verify the source and replay corrected records. No SQL template guesses a replacement quantity.

The staged price check accepts 0 through 500,000 cents inclusive. CSV ingestion requires a positive price. Freshness fails when the latest ingestion is more than 120 minutes old or no ingestion exists. Monitoring evaluates open deliveries once their expected time arrives and flags deliveries below the expected minimum.

Average order value is compared with healthy historical runs using a population z-score and a scaled median absolute deviation score. Absolute scores above 3 and 3.5 respectively trigger their statistical checks. At least three comparable historical runs are required. The seeded history is a fixed reference series. Statistical drift alone cannot authorize a repair.

### From proposal to commit

1. Monitoring derives repair scope from the full affected order population. A displayed sample is insufficient to authorize a write. Ambiguous batches or missing source evidence can prevent remediation.
2. The server accepts only allowlisted template IDs and validates request fields. Client or model SQL is never executed. SQL parameters bind the evidence-derived targets.
3. SQLite `Connection.backup()` copies the live connection to a separate `:memory:` database. The sandbox executes the template and rebuilds reporting marts. Baseline and candidate checks use the same evaluation instant through the HTTP workflow.
4. Validation requires the target failure to clear without introducing new violations or unverifiable regressions. Removal templates check surviving copies against their original values. The application persists a receipt containing SQL, revision, targets, table counts, KPI snapshots, checks and verdict. Dry runs can update audit records and counters while leaving live order data unchanged.
5. Explicit approval starts `BEGIN IMMEDIATE`. The server verifies the incident, revision, template, SQL and successful receipt, executes the candidate again and compares targets, counts and financial results. A mismatch rolls back the repair. A successful transaction advances the revision and records recovery.

HTTP 409 responses distinguish stale revisions, duplicate approvals, unvalidated repairs and changed post-check results. Review the refreshed incident before retrying. Rejected requests and blocked candidates are observable in counters. False Repairs Blocked counts rejected candidates and failed approval revalidations. It does not estimate a production error rate.

To reproduce a stale approval, open the same workspace in two browser tabs. Validate a schema repair in the first tab. Change simulated time to **+1 hour** in the second tab, then attempt approval in the first. Expect `409 STALE_REVISION`. The rejected attempt should leave orders unchanged and approval disabled even after reload. Review the updated revision, run the sandbox again and approve the new receipt.

### Local boundary

The default listener uses `127.0.0.1`. The server validates loopback Host names and the listening port, requires matching Origin headers for POST requests, rejects cross-site requests and restricts scripts to the same origin. The application has no user authentication, TLS termination or network-facing deployment configuration. Keep it on a trusted local machine.

**Local Ollama** is optional and disabled by default. When enabled, monitoring sends a short summary of verified findings to `http://127.0.0.1:11434/api/generate` using `llama3.2`. The request has a 1.5-second deadline. An unavailable service produces a visible degraded-mode notice and deterministic offline findings. Narrative output cannot select or execute repairs. The container's loopback interface is separate from the host's.

## Reproduce the ML evaluation

```sh
python3 -m dataguard --benchmark
```

The command prints JSON and exits without launching the server. The same benchmark is available on **ML benchmark** and at `/api/benchmark`.

The default seed is `42`. Six classes each contribute 90 training and 30 held-out examples, yielding **540 training examples and 180 test examples** with disjoint IDs. The classes are healthy, schema drift, duplicate IDs, missing batch, unusual revenue and freshness.

The model standardizes six features using training statistics and selects five neighbors by Euclidean distance. Their inverse-distance votes determine the predicted class. Inputs include invalid schema, duplicate, missing and outlier fractions, freshness lag and revenue deviation. Feature contributions show signed standard deviations from the training mean.

| Reported metric | Interpretation |
| --- | --- |
| Per-class precision | Correct predictions of a class divided by all predictions of that class |
| Per-class recall | Correct predictions of a class divided by its actual examples |
| F1 and macro F1 | Harmonic mean of precision and recall, then an equal-weight average over the six classes |
| False-alarm rate | Fraction of healthy examples classified as faulty |
| False-repair suggestion rate | Incorrect repairable predictions divided by all repairable predictions |
| Confusion matrix | Actual classes in rows and predicted classes in columns |

Metrics are reported as fractions in JSON. Use the command output for the exact current scores. It includes train/test IDs, class support and suggestion counts. The benchmark executes no repair SQL.

### Compare synthetic results with seeded incidents

Run this independent check from the repository root. Each injection uses a fresh in-memory SQLite database. It prints the synthetic scores alongside diagnoses from the actual seeded pipeline without touching the working database.

```sh
python3 - <<'PY'
from contextlib import closing
from dataguard import ml_benchmark, monitoring, storage

scores = ml_benchmark.run_heldout_benchmark(seed=42)
for key in ('macro_f1', 'false_alarm_rate', 'false_repair_suggestion_rate'):
    print(f'{key}: {scores[key]:.2%}')

for fault in ('schema_drift', 'duplicate_ids', 'missing_batch', 'unusual_revenue'):
    with closing(storage.init_db(':memory:')) as conn:
        storage.inject_fault(conn, fault)
        result = monitoring.run_monitoring_pass(conn)
        incident = next(item for item in result['detected_incidents']
                        if item['fault_type'] == fault)
        model = incident['ml_diagnosis']
        prediction = model['predicted_class']
        agreement = 'agree' if prediction == fault else 'DISAGREE'
        print(f'{fault}: {prediction} ({model["confidence"]:.1%}) {agreement}')
PY
```

**Verified checks govern repair eligibility.** In a seeded duplicate replay, five extra rows among 155 staged rows produced a `healthy` model prediction despite a critical uniqueness failure. The incident walkthrough highlights the disagreement and keeps the failed contract actionable. This weak signal illustrates why a synthetic aggregate score cannot guarantee correct diagnosis on operational data.

Confidence measures the winning share of neighbor votes. It is not a calibrated probability. Training uses generated, predominantly single-fault examples. Mixed failures, unfamiliar distributions and quantity violations can be misclassified. The benchmark does not establish production accuracy, causal attribution or the safety of a proposed SQL change.

## Verification and release evidence

Python tests require no third-party packages. Frontend and browser verification require Node.js 24, npm and an installed Chrome or Chromium browser. `playwright-core` is a development dependency. It does not install a browser.

```sh
python3 -m unittest
python3 -m compileall -q app.py dataguard
npm install
npm test
npm run e2e
```

The npm test script uses `node --test tests/*.test.mjs` for Node 24 compatibility. It includes the live release regressions, so Chrome and Python must be available for `npm test` as well as `npm run e2e`. If Chrome is installed in a nonstandard location, set `CHROME_PATH` to its executable before invoking either suite. Leave local Ollama unavailable during the end-to-end test so the degraded-service assertion is reproducible.

### Live release regressions

Run the five focused journeys independently with

```sh
node --test tests/live_release_regressions.test.mjs
```

Each journey launches installed Chrome against a real Python HTTP server on an ephemeral loopback port with its own temporary SQLite database. The tests compare browser actions and API responses with persisted order data, revisions, metrics and financial aggregates.

| Journey | Acceptance criteria |
| --- | --- |
| Mobile recovery at 390 × 844 | Inject drift using touch controls, expand source evidence, inspect the chart and finance node with the keyboard, review SQL and the 142-to-150 order diff, approve and reload. Reconcile GMV and saved evidence without viewport overflow. |
| Stale approval at 1440 × 900 | A second HTTP client advances the revision after validation. The first client receives a real 409, cannot reuse the cached receipt after reload and recovers only after fresh validation. |
| Model disagreement and overlapping faults | Compare the visible critical duplicate finding with the API's `healthy` prediction and confidence. Check technical evidence contrast, block unsafe deduplication, quarantine the corrupt price first and preserve the valid replay through final recovery. |
| Missing delivery | Quarantine the zero-row expectation, recheck and reload. Confirm that checks pass while the affected day, finance flag, narrative and visible status remain incomplete. Verify unchanged orders and GMV. |
| Post-import schema recovery | Import one USD order, reconcile the $39.98 increase, inject drift within one batch and approve recovery. Verify all 151 orders, the receipt and post-import GMV after reload. |

The regression suite also checks for unexpected browser exceptions, HTTP errors, request failures and viewport overflow. It reconciles the finance KPI against eligible staged rows and checks daily revenue and customer LTV totals independently. The expected stale-approval diagnostic is handled explicitly.

### End-to-end evidence

`npm run e2e` runs `e2e/browser_e2e.test.mjs` separately. It starts `python3 -m dataguard` on an ephemeral loopback port using a temporary database. It exercises chart hover, lineage inspection, schema drift, diagnosis, a blocked candidate, a valid sandbox receipt, explicit approval, duplicate refusal, reload persistence, invalid and valid CSV imports, simulated freshness, narrative fallback, benchmark results and comparison navigation.

It checks browser exceptions, unexpected console errors, request failures and mobile viewport overflow. Chrome's expected network diagnostic for the deliberately rejected CSV is accounted for separately. The test validates PNG dimensions and size at device scale factor 1 and writes the following release evidence.

| Artifact | Captured state |
| --- | --- |
| [Desktop PNG](evidence/desktop.png) | 1440 × 900, validated repair before approval |
| [Mobile PNG](evidence/mobile.png) | 390 × 844, recovered overview after CSV ingestion |

The release controller generates these screenshots during the final browser audit. They remain eligible for version control. Review the images visually in addition to checking test output. The journeys above describe executable acceptance criteria. Use the current test logs to determine whether a particular build passes.

## Docker

The runtime image uses `python:3.12-slim`, copies only application sources and static assets, runs as a non-root user and persists SQLite under `/app/data`. Node and browser tooling are excluded.

```sh
docker build -t dataguard-local .
docker run --rm --name dataguard -p 127.0.0.1:8765:8765 -v dataguard-data:/app/data dataguard-local
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). The container listens on `0.0.0.0` internally so the published port is reachable. Keep the host publication bound to `127.0.0.1` and use matching internal and external ports because the application checks the Host port. Avoid sharing the container network with untrusted workloads.

The Docker health check requests `/api/health`. It checks HTTP availability independently of pipeline health, so an intentionally broken pipeline can still have a healthy container. Reuse the named volume to retain state across container restarts.

## Schema drift workflow comparison

**Documentation comparison only. No live competitor trials were executed.** The comparison follows one producer regression from detection through replay and a later review. The producer sends `legacy_price_usd` instead of `unit_price_cents`.

The references are the [Monte Carlo Troubleshooting Agent documentation](https://docs.getmontecarlo.com/docs/troubleshooting-agent), [Soda documentation](https://docs.soda.io/) and [GitHub pull request review documentation](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/about-pull-request-reviews). Deployment and replay steps below describe a proposed engineering workflow around each tool.

| Step | Monte Carlo | Soda | GitHub diff review | DataGuard |
| --- | --- | --- | --- | --- |
| Detect | Start with an affected orders asset alert | Check required columns and missing values in the pipeline contract | Inspect the producer change and associated CI checks | Inject legacy prices and detect invalid staging rows |
| Investigate | Follow lineage and investigate upstream causes | Inspect failed checks and available samples | Trace the field mapping and discuss units with the author | Compare legacy values, staged nulls, lineage and GMV impact |
| Validate | Review proposed corrections and available verification evidence | Test the corrected mapping and rerun checks through orchestration | Review conversion SQL and regression results in the diff | Execute scoped SQL on a SQLite copy and compare counts, GMV and checks |
| Approve | Use the team's deployment approval process | Gate deployment on contract outcomes | Apply configured pull request review requirements | Approve the exact validated template and revision |
| Replay and return | Recheck the affected asset after replay and revisit the investigation | Rerun the affected pipeline and compare subsequent check results | Revisit the merged diff and verify runtime replay separately | Reopen the persisted receipt, resolution revision and audit history, then reinject drift |

### Acceptance gates

- Identify the missing cents field, affected order IDs and downstream finance impact.
- Convert a legacy USD value of 19.99 to 1,999 cents without changing raw evidence or staged row counts.
- Clear the target failure without introducing new failures. Reject and count a mismatched template.
- Require explicit approval against a current successful receipt. Refuse stale and duplicate approval without changing orders.
- Preserve evidence, financial changes and the resolution revision across reload.

### Planning estimates

These ranges assume one engineer, an existing pipeline and configured access. They are planning estimates, not measured competitor timings.

| Engineering task | Estimated effort |
| --- | --- |
| Reproduce drift and inspect affected rows locally | 5–10 minutes |
| Review SQL, validate the sandbox and approve recovery | 5–15 minutes |
| Add a producer contract and regression checks to an existing pipeline | 1–3 hours |
| Coordinate production replay and reconcile downstream totals | 2–6 hours, excluding access delays |

### Tradeoffs and recorded gaps

The local snapshot makes the failure repeatable and the data diff inspectable. Copying the database consumes memory proportional to its size. Four fixed templates constrain the write surface and make review manageable. Unrecognized or ambiguous failures require engineering investigation. Human approval adds latency while providing a deliberate opportunity to inspect evidence.

Contracts, code review and runtime investigation cover different stages of the same failure. Repairing staging leaves the original producer defect in place. A durable correction requires an upstream mapping change, regression coverage and reconciliation of any affected deliveries.

Competitor plan availability, permissions, verification coverage and replay automation were not independently tested. The exercise provides no evidence about warehouse-scale performance, distributed orchestration, production latency or team-level access controls.

## Operational limitations

DataGuard targets a single user on one machine. SQLite operations are serialized by the server, snapshots are read into memory and monitoring runs on demand or after mutations. There is no background scheduler, distributed locking, automatic failover, retention service or production warehouse connector. Historical reference runs are synthetic. Audit records are local and are not tamper-proof.

**Upstream replay requires manual reconciliation.** The public demo creates complete batches or a simulated zero-row delivery. For an overdue partial delivery, compare received order IDs and counts with the producer's batch manifest, recover genuine missing records upstream and reconcile the original batch expectation. A separate CSV import creates a new batch and cannot close an existing shortfall. After upstream reconciliation, rebuild reporting and recheck monitoring. Confirm the affected day, finance flag and verified GMV before relying on the totals. DataGuard provides no automated replay or partial-batch completion workflow.

Keep separate databases for experiments that need independent evidence. Back up important work using a consistent SQLite backup or after shutting down the application. Do not copy only the main database file while WAL writes are active.
