import sqlite3
import tempfile
import unittest
from pathlib import Path

from dataguard import monitoring, remediation, storage


RIGHT = 'normalize_schema_drift_v2'
WRONG = 'deduplicate_staging_orders'
KPI = 'exec_finance_kpi'
STAGE = 'stg_orders_validated'
DAILY = 'mart_daily_revenue'
LIVE = ('revision', 'raw_orders_ingest', 'expected_batches', STAGE,
        'quarantined_orders', DAILY, 'mart_customer_ltv', KPI, 'historical_runs')


class SandboxEvidenceHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'history.db'
        self.conn = storage.init_db(self.path)
        self.addCleanup(lambda: self.conn.close())
        self.prepare_incident()

    def prepare_incident(self):
        self.seed = self.state()
        self.fault = storage.inject_fault(self.conn, 'schema_drift')
        findings = monitoring.run_monitoring_pass(self.conn)['detected_incidents']
        self.assertEqual([item['fault_type'] for item in findings], ['schema_drift'])
        self.identifier = findings[0]['incident_id']
        self.assertEqual(findings[0]['recommended_template_id'], RIGHT)
        self.broken = self.state()
        self.sql = {item['template_id']: item['sql']
                    for item in remediation.list_templates()}

    def state(self):
        return storage.get_pipeline_snapshot(self.conn)

    def reopen(self):
        self.assertFalse(self.conn.in_transaction)
        self.conn.close()
        self.conn = storage.init_db(self.path)

    def incident(self, state):
        return next(item for item in state['incidents']
                    if item['incident_id'] == self.identifier)

    def assert_live_equal(self, actual, expected):
        for key in LIVE:
            self.assertEqual(actual[key], expected[key], key)

    def assert_metrics(self, baseline, **increments):
        expected = dict(baseline['metrics'])
        for key, amount in increments.items():
            expected[key] += amount
        self.assertEqual(self.state()['metrics'], expected)

    def dry(self, template):
        before = self.state()
        receipt = remediation.dry_run_remediation(self.conn, self.identifier, template)
        after = self.state()
        self.assertFalse(self.conn.in_transaction)
        self.assert_live_equal(after, before)
        self.assertEqual(self.incident(after)['dry_run_receipt'], receipt)
        self.assertEqual(receipt['incident_id'], self.identifier)
        self.assertEqual(receipt['revision'], before['revision'])
        self.assertEqual(receipt['template_id'], template)
        self.assertEqual(receipt['sql'], self.sql[template])
        self.assertIn('exec_finance_kpi', receipt['sql'].lower())
        self.assertEqual(receipt['before'][KPI], before[KPI])
        self.assertEqual(receipt['before'][DAILY], before[DAILY])
        valid = template == RIGHT
        self.assertIs(receipt['valid_for_approval'], valid)
        self.assertEqual(bool(receipt['blocked_reason']), not valid)
        checks = {row['check_name']: row['status'] for row in receipt['post_checks']}
        self.assertEqual(checks['schema_drift'], 'pass' if valid else 'fail')
        self.assertEqual(set(checks), {row['check_name'] for row in before['check_results']})
        if valid:
            self.assertEqual(set(checks.values()), {'pass'})
            targets = [{'batch_id': row['batch_id'], 'order_id': row['order_id'],
                        'stg_id': row['stg_id']} for row in before[STAGE]
                       if row['schema_valid'] == 0]
            self.assertTrue(targets)
            self.assertCountEqual(receipt['targets'], targets)
            self.assertEqual(receipt['after'][DAILY], self.seed[DAILY])
            for key in ('total_orders', 'total_gmv_cents', 'active_customers'):
                self.assertEqual(receipt['after'][KPI][key], self.seed[KPI][key])
            self.assertGreater(receipt['after'][KPI]['total_gmv_cents'],
                               receipt['before'][KPI]['total_gmv_cents'])
        else:
            self.assertEqual(receipt['targets'], [])
            self.assertEqual(receipt['before'], receipt['after'])
        for table in ('raw_orders_ingest', 'expected_batches', STAGE,
                      'quarantined_orders', DAILY, 'mart_customer_ltv', KPI):
            count = 1 if table == KPI else len(before[table])
            after_count = len(self.seed[DAILY]) if table == DAILY and valid else count
            self.assertEqual(receipt['table_diffs'][table],
                             {'before': count, 'after': after_count})
        self.assert_metrics(before, dry_runs_executed=1,
                            false_repairs_blocked=int(not valid))
        return receipt

    def history(self, *receipts):
        events = sorted((event for event in self.state()['audit_events']
                         if event['event_type'] == 'dry_run'),
                        key=lambda event: event['event_id'])
        self.assertEqual(len(events), len(receipts))
        self.assertEqual(len({event['event_id'] for event in events}), len(events))
        for event, receipt in zip(events, receipts):
            self.assertEqual(event['incident_id'], self.identifier)
            self.assertEqual(event['revision'], receipt['revision'])
            details = event['details']
            for key in ('template_id', 'valid_for_approval', 'table_diffs'):
                self.assertEqual(details[key], receipt[key])
            self.assertIn('receipt', details)
            self.assertEqual(details['receipt'], receipt)
        return events

    def refuse(self, template, revision, code):
        before = self.state()
        with self.assertRaises(remediation.RemediationConflictError) as caught:
            remediation.apply_remediation(self.conn, self.identifier, template, revision)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.conn.in_transaction)
        after = self.state()
        self.assert_live_equal(after, before)
        self.assertEqual(after['incidents'], before['incidents'])
        self.assertEqual(after['audit_events'], before['audit_events'])
        self.assert_metrics(before, stale_approvals_refused=int(code == 'STALE_REVISION'))

    def test_midnight_repair_restores_missing_reporting_day(self):
        self.conn.close()
        self.path = self.path.with_name('midnight.db')
        self.conn = storage.init_db(self.path)
        # Put only the newest eight orders on the new UTC day.
        with self.conn:
            self.conn.execute('''UPDATE stg_orders_validated SET created_at =
                CASE WHEN stg_id IN (
                    SELECT stg_id FROM stg_orders_validated
                    ORDER BY stg_id DESC LIMIT 8
                ) THEN '2026-01-02T00:00:00Z'
                ELSE '2026-01-01T23:59:00Z' END''')
            storage.rebuild_marts(self.conn)
        self.prepare_incident()
        self.assertEqual([(row['day'], row['order_count']) for row in self.seed[DAILY]],
                         [('2026-01-01', 142), ('2026-01-02', 8)])
        self.assertEqual(self.broken[DAILY], self.seed[DAILY][:1])
        blocked = self.dry(WRONG)
        passed = self.dry(RIGHT)
        self.assertEqual(blocked['table_diffs'][DAILY], {'before': 1, 'after': 1})
        self.assertEqual(passed['table_diffs'][DAILY], {'before': 1, 'after': 2})
        self.assertEqual(passed['after']['row_counts'][DAILY], 2)
        self.assertEqual(blocked['after']['row_counts'][DAILY], 1)
        self.reopen()
        self.assert_live_equal(self.state(), self.broken)
        self.history(blocked, passed)
        self.assert_metrics(self.broken, dry_runs_executed=2, false_repairs_blocked=1)
        result = remediation.apply_remediation(self.conn, self.identifier, RIGHT,
                                               passed['revision'])
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(self.state()[DAILY], self.seed[DAILY])
        self.history(blocked, passed)

    def test_both_receipts_survive_revision_recheck_and_restart(self):
        blocked = self.dry(WRONG)
        first = self.history(blocked)
        passed = self.dry(RIGHT)
        self.assertNotEqual(blocked, passed)
        original = self.history(blocked, passed)
        self.assertEqual(original[:1], first)
        self.assert_metrics(self.broken, dry_runs_executed=2, false_repairs_blocked=1)

        revision = storage.set_runtime_options(self.conn, clock_offset_minutes=10)
        self.assertGreater(revision, passed['revision'])
        result = monitoring.run_monitoring_pass(self.conn)
        self.assertEqual([item['incident_id'] for item in result['detected_incidents']],
                         [self.identifier])
        self.reopen()
        state = self.state()
        incident = self.incident(state)
        self.assertEqual(incident['status'], 'open')
        self.assertEqual(incident['detection_revision'], revision)
        self.assertIsNone(incident['dry_run_receipt'])
        self.assertEqual(self.history(blocked, passed), original)
        self.refuse(RIGHT, passed['revision'], 'STALE_REVISION')
        self.refuse(RIGHT, revision, 'UNVALIDATED_REPAIR')
        self.assert_metrics(self.broken, dry_runs_executed=2, false_repairs_blocked=1,
                            monitoring_runs=1, stale_approvals_refused=1)
        fresh = self.dry(RIGHT)
        self.assertEqual(fresh['revision'], revision)
        applied = remediation.apply_remediation(self.conn, self.identifier, RIGHT, revision)
        self.assertEqual(applied['status'], 'resolved')
        self.reopen()
        final = self.state()
        self.assertEqual(final['revision'], revision + 1)
        self.assertEqual(final[KPI]['total_gmv_cents'], self.seed[KPI]['total_gmv_cents'])
        self.assertEqual(self.history(blocked, passed, fresh)[:2], original)
        self.assert_metrics(self.broken, dry_runs_executed=3, false_repairs_blocked=1,
                            monitoring_runs=1, stale_approvals_refused=1,
                            incidents_resolved=1)

    def test_replaced_passing_receipt_cannot_authorize_same_revision(self):
        passed = self.dry(RIGHT)
        blocked = self.dry(WRONG)
        self.assertEqual(passed['revision'], blocked['revision'])
        self.reopen()
        self.assertEqual(self.incident(self.state())['dry_run_receipt'], blocked)
        self.refuse(RIGHT, passed['revision'], 'UNVALIDATED_REPAIR')
        self.refuse(WRONG, blocked['revision'], 'UNVALIDATED_REPAIR')
        self.assert_metrics(self.broken, dry_runs_executed=2, false_repairs_blocked=1)
        self.history(passed, blocked)

    def test_failed_audit_insert_rolls_back_receipt_and_both_counters(self):
        passed = self.dry(RIGHT)
        before = self.state()
        self.conn.execute('''CREATE TEMP TRIGGER reject_sandbox_audit
            BEFORE INSERT ON main.audit_events WHEN NEW.event_type = 'dry_run'
            BEGIN SELECT RAISE(ABORT, 'sandbox audit unavailable'); END''')
        self.conn.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'sandbox audit unavailable'):
            remediation.dry_run_remediation(self.conn, self.identifier, WRONG)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.state(), before)
        self.reopen()
        self.assertEqual(self.state(), before)
        self.assert_metrics(self.broken, dry_runs_executed=1)
        self.assertEqual(self.incident(self.state())['dry_run_receipt'], passed)
        result = remediation.apply_remediation(self.conn, self.identifier, RIGHT,
                                               passed['revision'])
        self.assertEqual(result['status'], 'resolved')
        self.assert_metrics(self.broken, dry_runs_executed=1, incidents_resolved=1)
        self.history(passed)

    def test_failed_passing_audit_cannot_replace_blocked_receipt(self):
        blocked = self.dry(WRONG)
        before = self.state()
        self.conn.execute('''CREATE TEMP TRIGGER reject_passing_audit
            BEFORE INSERT ON main.audit_events WHEN NEW.event_type = 'dry_run'
            BEGIN SELECT RAISE(ABORT, 'passing audit unavailable'); END''')
        self.conn.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'passing audit unavailable'):
            remediation.dry_run_remediation(self.conn, self.identifier, RIGHT)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.state(), before)
        self.reopen()
        self.assertEqual(self.state(), before)
        self.refuse(RIGHT, blocked['revision'], 'UNVALIDATED_REPAIR')
        self.assert_metrics(self.broken, dry_runs_executed=1, false_repairs_blocked=1)
        self.history(blocked)


if __name__ == '__main__':
    unittest.main()
