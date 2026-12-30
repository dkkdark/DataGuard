"""Documentation-based comparison for a reproducible schema drift exercise."""


def get_workflow_comparison():
    return {
        'scenario': 'schema_drift — a producer sends legacy_price_usd instead of unit_price_cents.',
        'disclaimer': ('Documentation comparison only. No live competitor access, trials or '
                       'hands-on testing. Effort ranges are planning estimates for one engineer '
                       'with an existing pipeline and configured access.'),
        'sources': [
            {'label': 'Monte Carlo Troubleshooting Agent',
             'url': 'https://docs.getmontecarlo.com/docs/troubleshooting-agent'},
            {'label': 'Soda documentation', 'url': 'https://docs.soda.io/'},
            {'label': 'GitHub pull request reviews',
             'url': 'https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/about-pull-request-reviews'},
        ],
        'rows': [
            {
                'step': '1. Detect schema drift',
                'monte_carlo': 'Start from a monitor alert for the affected orders asset.',
                'soda': 'Declare the required price field and check its schema and missing values during the pipeline run.',
                'github': 'Inspect the producer change in a pull request. Runtime detection requires a separate check.',
                'dataguard': 'Inject legacy prices locally and recheck staging for null cents and invalid schema flags.',
            },
            {
                'step': '2. Investigate lineage',
                'monte_carlo': 'Use the troubleshooting agent to follow lineage and investigate likely upstream causes.',
                'soda': 'Use failed contract checks and available samples to narrow the investigation to the producer mapping.',
                'github': 'Trace the changed field through the mapping diff and discuss the expected units with its owner.',
                'dataguard': 'Inspect raw legacy USD values, affected staged orders, downstream revenue and the offline diagnosis.',
            },
            {
                'step': '3. Validate a candidate',
                'monte_carlo': 'Review proposed fixes and verification evidence from the troubleshooting workflow.',
                'soda': 'Correct the mapping in a test environment and rerun contract checks through orchestration.',
                'github': 'Review the SQL diff and inspect any configured CI results for conversion and regression cases.',
                'dataguard': 'Dry-run the scoped conversion in a SQLite sandbox. Compare counts, GMV and post-checks before approval.',
            },
            {
                'step': '4. Review and approve',
                'monte_carlo': 'Route the proposed correction through the team’s deployment and approval process.',
                'soda': 'Use the check result as a pipeline gate and deploy the reviewed producer or transformation change.',
                'github': 'Request review and approve the pull request under the repository’s configured rules.',
                'dataguard': 'Approve the exact validated template and revision. A stale or repeated approval is refused.',
            },
            {
                'step': '5. Replay and revisit',
                'monte_carlo': 'Recheck the affected asset after replay and revisit the incident investigation.',
                'soda': 'Rerun the affected pipeline and compare subsequent contract results with the failed run.',
                'github': 'Revisit the merged diff and review discussion. Verify replay separately against runtime data.',
                'dataguard': 'Reopen the persisted incident after refresh and compare its receipt, resolved revision and audit history. Reinject drift to repeat the exercise.',
            },
        ],
        'acceptance_gates': [
            'Detection identifies the missing cents field and connects the affected orders to downstream GMV.',
            'A legacy price of 19.99 USD converts to 1999 cents without changing source rows or order counts.',
            'Sandbox checks clear the target failure and introduce no new failures. A wrong template is blocked and counted.',
            'Only an explicitly approved receipt for the current revision can commit. Duplicate approval leaves data unchanged.',
            'After reload, incident evidence, KPI changes and the resolution revision remain inspectable.',
        ],
        'effort_ranges': [
            'Reproduce drift and inspect affected rows locally: 5–10 minutes.',
            'Review SQL, validate the sandbox and approve a matching repair: 5–15 minutes.',
            'Add a producer contract and regression checks to an existing pipeline: 1–3 hours.',
            'Coordinate a production replay and reconcile downstream totals: 2–6 hours, excluding access delays.',
        ],
        'tradeoffs': [
            'A local snapshot makes the failure repeatable and the data diff inspectable. Copying a large database increases memory use.',
            'Four fixed templates constrain writes and make review tractable. Unrecognized failures require an engineer.',
            'Human approval adds a review step and protects against applying a stale candidate.',
            'Contract checks and pull request review complement runtime investigation and operational replay.',
        ],
        'gaps': [
            'Competitor plan availability, permissions, verification coverage and replay automation were not independently tested.',
            'The local exercise does not measure warehouse scale, distributed orchestration, team access controls or production latency.',
            'Repairing staged prices leaves the producer contract unchanged. A lasting fix requires an upstream change.',
            'Missing source deliveries remain incomplete until the original data is supplied.',
        ],
    }
