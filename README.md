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
2. **Break the pipeline.** Choose **Schema drift** and press **Break Pipeline**. On a fresh seed, eight orders receive a legacy USD price field. Their staged cents become null and verified GMV falls.
3. **Investigate.** Follow the incident from raw ingestion through validated orders to daily revenue, customer lifetime value and the finance KPI. Compare the failed check, source samples and k-NN prediction.
4. **Test a wrong repair.** Select the deduplication template and run **Sandbox Dry-Run**. Verify that approval stays disabled and False Repairs Blocked increases. The staged rows, GMV and data revision should remain unchanged.
5. **Validate the correction.** Select **Normalize legacy USD prices**. Inspect the SQL and run the sandbox again. Compare the before and after GMV, target rows and post-checks. The staged row count should stay at 150 and projected GMV should recover to the baseline.
6. **Approve explicitly.** Press **Approve & Apply Fix**. Confirm that the revision advances, monitoring passes and the incident is resolved. Repeated approval must be refused.
7. **Revisit the evidence.** Reload the page, open the resolved incident and compare the stored receipt with the activity log. Inject schema drift again to repeat the workflow.

Changing a template, selecting an incident or mutating pipeline state can clear approval. Run a fresh sandbox validation whenever the interface requests it. A conflict means the server could not authorize that receipt against current state.

### Other failure scenarios

| Fault | Fresh-seed effect | Recovery and residual risk |
| --- | --- | --- |
| Duplicate IDs | Five staged rows are replayed, inflating counts and revenue | Keep the earliest staged copy and archive later copies. Review whether the earliest copy is authoritative for real data. |
| Missing batch | An overdue delivery expects 50 rows and receives zero | Quarantine the missing expectation. The affected reporting day remains **incomplete** until genuine source data is reconciled. |
| Unusual revenue | A staged price becomes 9,999,900 cents | Archive and remove the out-of-range staged order. Reconcile the original order upstream. |
| Freshness | Select **+3 hours** to breach the 120-minute ingestion limit | Restore **Now** and recheck. An actual overdue feed requires a new delivery. No SQL repair is offered. |

A successful check following missing-batch quarantine does not establish complete revenue. Check the reporting completeness flag separately. DataGuard refuses to synthesize missing source rows. The demo has no automated upstream replay connector.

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
- USD, EUR and GBP are accepted. Server reporting uses schema-valid USD orders with known prices. There is no foreign-exchange conversion. Gross GMV does not account for refunds or payment settlement.
- Formula-like values are rejected. A rejected import rolls back the entire batch and records the rejection.
- The CSV limit is 512 KiB and 2,000 orders. The HTTP JSON body limit is 1 MiB. The server bounds the number and size of error messages.

Use synthetic or non-sensitive data. Imported orders and incident evidence persist locally in plaintext SQLite storage.

## Architecture and repair safety

| Component | Responsibility |
| --- | --- |
| `dataguard/storage.py` | WAL-mode SQLite schema, seed generation, ingestion, fault injection, revisions and snapshots |
| `dataguard/monitoring.py` | Contract and statistical checks, lineage traversal, incident persistence and optional local narrative |
| `dataguard/ml_benchmark.py` | Offline nearest-neighbor inference and reproducible held-out evaluation |
| `dataguard/remediation.py` | Fixed SQL templates, target selection, sandbox receipts and transactional approval |
| `dataguard/server.py` | Local HTTP API, request validation, operation serialization and reporting refresh |
| `dataguard/static/` | Zero-build HTML, CSS and JavaScript console |
| `dataguard/comparison.py` | Documentation-based workflow comparison and acceptance criteria |

The lineage graph connects `raw_orders_ingest` to `stg_orders_validated`, then branches into `mart_daily_revenue` and `mart_customer_ltv` before converging on `exec_finance_kpi`.

Monitoring evaluates schema validity, positive quantities, unique IDs, expected deliveries, price bounds and freshness. It also compares average order value with healthy historical runs using a population z-score and a scaled median absolute deviation score. Absolute scores above 3 and 3.5 respectively trigger their statistical checks. At least three comparable historical runs are required. The seeded history is a fixed reference series.

### From proposal to commit

1. Monitoring derives repair scope from the full affected order population. A displayed sample is insufficient to authorize a write. Ambiguous batches or missing source evidence can prevent remediation.
2. The server accepts only allowlisted template IDs and validates request fields. Client or model SQL is never executed. SQL parameters bind the evidence-derived targets.
3. SQLite `Connection.backup()` copies the live connection to a separate `:memory:` database. The sandbox executes the template and rebuilds reporting marts. Baseline and candidate checks use the same evaluation instant.
4. Validation requires the target failure to clear without introducing new violations or unverifiable regressions. The application persists a receipt containing SQL, revision, targets, table counts, KPI snapshots, checks and verdict. Dry runs can update audit records and counters while leaving live order data unchanged.
5. Explicit approval starts `BEGIN IMMEDIATE`. The server verifies the incident, revision, template, SQL and successful receipt, executes the candidate again and compares targets, counts and financial results. A mismatch rolls back the repair. A successful transaction advances the revision and records recovery.

HTTP 409 responses distinguish stale revisions, duplicate approvals, unvalidated repairs and changed post-check results. Review the refreshed incident before retrying. Rejected requests and blocked candidates are observable in counters. A blocked candidate is an attempted repair rejected by validation, not a measured production error rate.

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

**Verified checks govern repair eligibility.** In a seeded duplicate replay, five extra rows among 155 staged rows produced a `healthy` model prediction despite a critical uniqueness failure. The failed contract remains actionable. This weak signal illustrates why a synthetic aggregate score cannot guarantee correct diagnosis on operational data.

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

The npm unit-test script uses `node --test tests/*.test.mjs` for Node 24 compatibility. If Chrome is installed in a nonstandard location, set `CHROME_PATH` to its executable before invoking the browser suite. Leave local Ollama unavailable during this test so the degraded-service assertion is reproducible.

The browser suite starts `python3 -m dataguard` on an ephemeral loopback port using a temporary database. It exercises chart hover, lineage inspection, schema drift, diagnosis, a blocked candidate, a valid sandbox receipt, explicit approval, duplicate refusal, reload persistence, invalid and valid CSV imports, simulated freshness, narrative fallback, benchmark results and comparison navigation.

It checks browser exceptions, unexpected console errors, request failures and mobile viewport overflow. Chrome's expected network diagnostic for the deliberately rejected CSV is accounted for separately. The test validates PNG dimensions and size at device scale factor 1 and writes the following release evidence.

| Artifact | Captured state |
| --- | --- |
| [Desktop PNG](evidence/desktop.png) | 1440 × 900, validated repair before approval |
| [Mobile PNG](evidence/mobile.png) | 390 × 844, recovered overview after CSV ingestion |

The screenshots are generated by the live browser suite and intentionally remain eligible for version control. Review the images visually in addition to checking test output.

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

Keep separate databases for experiments that need independent evidence. Back up important work using a consistent SQLite backup or after shutting down the application. Do not copy only the main database file while WAL writes are active.
