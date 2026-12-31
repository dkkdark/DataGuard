import tempfile
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dataguard import monitoring, remediation, storage


DAILY = 'mart_daily_revenue'
KPI = 'exec_finance_kpi'
STAGE = 'stg_orders_validated'
RAW = 'raw_orders_ingest'
LTV = 'mart_customer_ltv'
MISSING = 'quarantine_missing_source_batch'
SCHEMA = 'normalize_schema_drift_v2'
POPULATED = '2020-03-14'
ABSENT = '2020-03-19'
HEADER = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at\n'


class PartialDeliveryReportingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'partial.db'
        self.conn = storage.init_db(self.path)
        self.addCleanup(lambda: self.conn.close())
        storage.ingest_orders_csv(
            self.conn, HEADER +
            'QA-A,QA-C1,QA-SKU,2,5010,USD,paid,2020-03-14T12:00:00Z\n' +
            'QA-B,QA-C2,QA-SKU,1,9850,USD,paid,2020-03-15T12:00:00Z\n',
            'QA-CONTROL')
        self.original = self.snapshot()
        self.assertNotIn(ABSENT, {r['day'] for r in self.original[DAILY]})

    def snapshot(self):
        return storage.get_pipeline_snapshot(self.conn)

    def expectations(self, *rows):
        with self.conn:
            self.conn.executemany(
                'INSERT INTO expected_batches '
                '(batch_id,expected_by,expected_min_rows,delivered_rows,'
                'source_status,resolution_state) VALUES (?,?,10,?,?,?)', rows)
            storage.bump_revision(self.conn)
            storage.rebuild_marts(self.conn)

    def assert_finance(self, report, staged, incomplete=()):
        verified = [r for r in staged if r['schema_valid'] == 1 and
                    r['currency'] == 'USD' and r['unit_price_cents'] is not None]
        days = defaultdict(list)
        customers = defaultdict(list)
        for row in verified:
            stamp = datetime.fromisoformat(row['created_at'].replace('Z', '+00:00'))
            days[stamp.astimezone(timezone.utc).date().isoformat()].append(row)
            customers[row['customer_id']].append(row)

        def gross(rows):
            return sum(r['quantity'] * r['unit_price_cents'] for r in rows)

        expected = []
        for day in sorted(set(days) | set(incomplete)):
            rows = days[day]
            expected.append({
                'day': day, 'order_count': len(rows),
                'distinct_orders': len({r['order_id'] for r in rows}),
                'gross_revenue_cents': gross(rows),
                'avg_order_cents': gross(rows) / len(rows) if rows else None,
                'completeness_status': 'incomplete' if day in incomplete else 'complete',
            })
        self.assertEqual(report[DAILY], expected)
        kpi = report[KPI]
        self.assertEqual(kpi['health_flag'], 'incomplete' if incomplete else 'healthy')
        self.assertEqual(kpi['total_orders'], len(verified))
        self.assertEqual(kpi['total_gmv_cents'], gross(verified))
        self.assertEqual(kpi['active_customers'], len(customers))
        self.assertAlmostEqual(kpi['avg_order_value_cents'], gross(verified) / len(verified))
        self.assertEqual(sum(r['order_count'] for r in report[DAILY]), kpi['total_orders'])
        self.assertEqual(sum(r['gross_revenue_cents'] for r in report[DAILY]),
                         kpi['total_gmv_cents'])
        if LTV in report:
            self.assertEqual(report[LTV], [
                {'customer_id': customer, 'order_count': len(rows),
                 'lifetime_value_cents': gross(rows),
                 'last_order_at': max(r['created_at'] for r in rows)}
                for customer, rows in sorted(customers.items())])

    def assert_unchanged(self, before, after, keys):
        for key in keys:
            self.assertEqual(after[key], before[key], key)

    def missing_incident(self, delivered):
        result = monitoring.run_monitoring_pass(self.conn)
        self.assertFalse(result['healthy'])
        check = next(c for c in result['checks'] if c['check_name'] == 'missing_batch')
        self.assertEqual((check['status'], check['observed_value']), ('fail', '1'))
        findings = [i for i in result['detected_incidents'] if i['fault_type'] == 'missing_batch']
        self.assertEqual(len(findings), 1)
        incident = findings[0]
        self.assertEqual(incident['evidence']['batch_id'], 'PARTIAL')
        self.assertEqual(incident['evidence']['missing_rows'], 10 - delivered)
        self.assertEqual(incident['evidence']['sample_rows'][0]['delivered_rows'], delivered)
        self.assertIsNone(incident['recommended_template_id'])
        return incident

    def test_one_of_ten_marks_only_populated_utc_day(self):
        self.expectations(('PARTIAL', '2020-03-15T00:30:00+02:00', 1, 'partial', 'open'))
        self.missing_incident(1)
        state = self.snapshot()
        self.assert_unchanged(self.original, state, (RAW, STAGE, LTV, 'quarantined_orders'))
        self.assert_finance(state, self.original[STAGE], {POPULATED})
        self.assertIn('incomplete', monitoring.evaluate_snapshot(state)['narrative']['text'].lower())
        self.assertEqual(next(r for r in state[DAILY] if r['day'] == POPULATED), {
            'day': POPULATED, 'order_count': 1, 'distinct_orders': 1,
            'gross_revenue_cents': 10020, 'avg_order_cents': 10020.0,
            'completeness_status': 'incomplete'})

    def test_nine_of_ten_adds_earlier_absent_utc_day_without_source_writes(self):
        self.expectations(('PARTIAL', '2020-03-18T23:30:00-03:00', 9, 'partial', 'open'))
        self.missing_incident(9)
        state = self.snapshot()
        self.assert_unchanged(self.original, state, (RAW, STAGE, LTV, 'quarantined_orders'))
        self.assert_finance(state, self.original[STAGE], {ABSENT})
        self.assertEqual(next(r for r in state[DAILY] if r['day'] == ABSENT), {
            'day': ABSENT, 'order_count': 0, 'distinct_orders': 0,
            'gross_revenue_cents': 0, 'avg_order_cents': None,
            'completeness_status': 'incomplete'})
        storage.rebuild_marts(self.conn)
        self.conn.close()
        self.conn = storage.init_db(self.path)
        restored = self.snapshot()
        self.assert_unchanged(state, restored, (RAW, STAGE, DAILY, LTV, 'expected_batches', 'revision'))
        self.assert_finance(restored, self.original[STAGE], {ABSENT})

    def test_complete_excess_and_future_open_expectations_stay_healthy(self):
        future = datetime.now(timezone.utc) + timedelta(days=30)
        self.expectations(
            ('EXACT', POPULATED + 'T09:00:00Z', 10, 'delivered', 'open'),
            ('EXCESS', ABSENT + 'T09:00:00Z', 11, 'delivered', 'open'),
            ('FUTURE-ZERO', future.isoformat(), 0, 'missing', 'open'),
            ('FUTURE-PARTIAL', (future + timedelta(days=1)).isoformat(), 9, 'partial', 'open'))
        result = monitoring.run_monitoring_pass(self.conn)
        self.assertTrue(result['healthy'], result['checks'])
        self.assertFalse(result['detected_incidents'])
        state = self.snapshot()
        self.assert_unchanged(self.original, state, (RAW, STAGE, DAILY, LTV))
        self.assert_finance(state, self.original[STAGE])

    def test_named_now_controls_due_instant_and_rebuild_is_repeatable(self):
        self.expectations(('PARTIAL', '2020-03-15T00:30:00+02:00', 9, 'partial', 'open'))
        for now, incomplete in [('2020-03-14T22:29:59Z', set()),
                                ('2020-03-14T22:30:00+00:00', {POPULATED}),
                                ('2020-03-14T22:30:01Z', {POPULATED}),
                                ('2020-03-14T22:29:59Z', set())]:
            with self.subTest(now=now), self.conn:
                for statement in remediation._REBUILD:
                    self.conn.execute(statement, {'now': now})
                state = self.snapshot()
                self.assertEqual(state[KPI]['updated_at'], now)
                self.assert_finance(state, self.original[STAGE], incomplete)
                self.assert_unchanged(self.original, state, (RAW, STAGE, LTV))

    def test_partial_cannot_be_quarantined_even_by_explicit_request(self):
        self.expectations(('PARTIAL', ABSENT + 'T07:00:00Z', 9, 'partial', 'open'))
        incident = self.missing_incident(9)
        before = self.snapshot()
        identifier = incident['incident_id']
        receipt = remediation.dry_run_remediation(self.conn, identifier, MISSING)
        self.assertIs(receipt['valid_for_approval'], False)
        self.assertTrue(receipt['blocked_reason'])
        self.assertEqual(receipt['targets'], [])
        self.assertEqual(receipt['before'], receipt['after'])
        with self.assertRaises(remediation.RemediationConflictError) as caught:
            remediation.apply_remediation(self.conn, identifier, MISSING, receipt['revision'])
        self.assertEqual(caught.exception.code, 'UNVALIDATED_REPAIR')
        self.assertEqual(caught.exception.status, 409)
        after = self.snapshot()
        self.assert_unchanged(before, after, (RAW, STAGE, DAILY, KPI, LTV, 'expected_batches',
                                              'quarantined_orders', 'revision'))
        self.assertEqual(after['metrics']['false_repairs_blocked'],
                         before['metrics']['false_repairs_blocked'] + 1)
        saved = next(i for i in after['incidents'] if i['incident_id'] == identifier)
        self.assertEqual(saved['status'], 'open')
        self.assertIsNone(saved['resolved_revision'])
        self.assertIsNone(saved['recommended_template_id'])
        self.assert_finance(after, self.original[STAGE], {ABSENT})

    def test_zero_delivery_quarantine_keeps_reporting_incomplete(self):
        self.expectations(('ZERO', ABSENT + 'T08:00:00Z', 0, 'missing', 'open'))
        result = monitoring.run_monitoring_pass(self.conn)
        incident = next(i for i in result['detected_incidents'] if i['fault_type'] == 'missing_batch')
        self.assertEqual(incident['recommended_template_id'], MISSING)
        identifier = incident['incident_id']
        receipt = remediation.dry_run_remediation(self.conn, identifier, MISSING)
        self.assertTrue(receipt['valid_for_approval'], receipt['blocked_reason'])
        for key in ('before', 'after'):
            self.assert_finance(receipt[key], self.original[STAGE], {ABSENT})
        remediation.apply_remediation(self.conn, identifier, MISSING, receipt['revision'])
        storage.rebuild_marts(self.conn)
        state = self.snapshot()
        batch = next(b for b in state['expected_batches'] if b['batch_id'] == 'ZERO')
        self.assertEqual((batch['delivered_rows'], batch['resolution_state']),
                         (0, 'quarantined_missing_source'))
        self.assert_unchanged(self.original, state, (RAW, STAGE, LTV, 'quarantined_orders'))
        self.assert_finance(state, self.original[STAGE], {ABSENT})
        recheck = monitoring.run_monitoring_pass(self.conn)
        self.assertTrue(recheck['healthy'])
        self.assertIn('incomplete', recheck['narrative']['text'].lower())

    def test_unrelated_schema_repair_preserves_partial_in_sandbox_and_commit(self):
        self.expectations(('PARTIAL', '2020-03-18T23:30:00-03:00', 1, 'partial', 'open'))
        storage.inject_fault(self.conn, 'schema_drift')
        partial = self.missing_incident(1)
        broken = self.snapshot()
        schema = next(i for i in broken['incidents'] if i['fault_type'] == 'schema_drift')
        self.assertEqual(schema['recommended_template_id'], SCHEMA)
        self.assertTrue(any(r['schema_valid'] == 0 for r in broken[STAGE]))
        identifier = schema['incident_id']
        receipt = remediation.dry_run_remediation(self.conn, identifier, SCHEMA)
        self.assertTrue(receipt['valid_for_approval'], receipt['blocked_reason'])
        self.assertEqual(receipt['revision'], broken['revision'])
        self.assert_unchanged(broken, self.snapshot(), (RAW, STAGE, DAILY, KPI, LTV,
                              'expected_batches', 'quarantined_orders', 'revision'))
        applied = remediation.apply_remediation(self.conn, identifier, SCHEMA, receipt['revision'])
        self.assertEqual(applied['status'], 'resolved')
        self.assertEqual(applied['revision'], broken['revision'] + 1)
        for outcome in (receipt, applied):
            checks = {c['check_name']: c['status'] for c in outcome['post_checks']}
            self.assertEqual(checks['schema_drift'], 'pass')
            self.assertEqual(checks['missing_batch'], 'fail')
        remaining = self.missing_incident(1)
        self.assertEqual(remaining['incident_id'], partial['incident_id'])
        fixed = self.snapshot()
        self.assert_unchanged(broken, fixed, (RAW, 'expected_batches', 'quarantined_orders'))
        self.assertEqual(fixed[LTV], self.original[LTV])
        self.assertEqual(len(fixed[STAGE]), len(self.original[STAGE]))
        for actual, expected in zip(fixed[STAGE], self.original[STAGE]):
            for key, value in expected.items():
                if key != 'validation_note':
                    self.assertEqual(actual[key], value, (actual['order_id'], key))
        statuses = {i['incident_id']: i['status'] for i in fixed['incidents']}
        self.assertEqual(statuses[identifier], 'resolved')
        self.assertEqual(statuses[partial['incident_id']], 'open')
        self.assert_finance(receipt['before'], broken[STAGE], {ABSENT})
        for report in (receipt['after'], applied['after'], fixed):
            self.assert_finance(report, self.original[STAGE], {ABSENT})
        self.assertEqual(receipt['after'][DAILY], fixed[DAILY])
        self.assertGreater(fixed[KPI]['total_gmv_cents'], broken[KPI]['total_gmv_cents'])


if __name__ == '__main__':
    unittest.main()
