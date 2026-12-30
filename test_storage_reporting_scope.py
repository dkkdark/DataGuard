import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

from dataguard import monitoring, remediation, storage


HEADER = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at\n'
STAGE = 'stg_orders_validated'
RAW = 'raw_orders_ingest'
DAILY = 'mart_daily_revenue'
LTV = 'mart_customer_ltv'
KPI = 'exec_finance_kpi'


def order(identifier, customer, currency='USD', price=5000, day='2024-01-15'):
    return f'{identifier},{customer},SKU-QA,2,{price},{currency},paid,{day}T12:00:00Z\n'


class StorageReportingScopeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'reporting.db'
        self.conn = storage.init_db(self.path)
        self.addCleanup(lambda: self.conn.close())

    def snapshot(self):
        return storage.get_pipeline_snapshot(self.conn)

    def reopen(self, before):
        self.conn.close()
        self.conn = storage.init_db(self.path)
        restored = self.snapshot()
        for key in (RAW, STAGE, DAILY, LTV, KPI, 'expected_batches', 'revision'):
            self.assertEqual(restored[key], before[key], key)
        return restored

    def import_orders(self, mixed=True):
        storage.ingest_orders_csv(self.conn, HEADER + order('QA-USD', 'QA-SHARED'), 'QA-SINGLE')
        if mixed:
            foreign = (order('QA-EUR', 'QA-SHARED', 'EUR', 400000, '2024-01-16') +
                       order('QA-GBP', 'QA-FOREIGN', 'GBP', 350000))
            storage.ingest_orders_csv(self.conn, HEADER + foreign, 'QA-FOREIGN-BATCH')
        return self.snapshot()

    def assert_reporting(self, report, rows, incomplete=()):
        verified = [r for r in rows if r['currency'] == 'USD' and
                    r['schema_valid'] == 1 and r['unit_price_cents'] is not None]
        days = defaultdict(list)
        customers = defaultdict(list)
        for row in verified:
            days[row['created_at'][:10]].append(row)
            customers[row['customer_id']].append(row)

        def gross(group):
            return sum(r['quantity'] * r['unit_price_cents'] for r in group)

        kpi = report[KPI]
        self.assertEqual(kpi['total_orders'], len(verified))
        self.assertEqual(kpi['active_customers'], len(customers))
        self.assertEqual(kpi['total_gmv_cents'], gross(verified))
        self.assertAlmostEqual(kpi['avg_order_value_cents'],
                               gross(verified) / len(verified) if verified else 0)
        if incomplete:
            self.assertEqual(kpi['health_flag'], 'incomplete')
        daily = {r['day']: r for r in report[DAILY]}
        self.assertEqual(set(daily), set(days) | set(incomplete))
        for day, record in daily.items():
            group = days[day]
            self.assertEqual(record['order_count'], len(group))
            self.assertEqual(record['distinct_orders'], len({r['order_id'] for r in group}))
            self.assertEqual(record['gross_revenue_cents'], gross(group))
            if group:
                self.assertAlmostEqual(record['avg_order_cents'], gross(group) / len(group))
            else:
                self.assertIsNone(record['avg_order_cents'])
            self.assertEqual(record['completeness_status'],
                             'incomplete' if day in incomplete else 'complete')
        if LTV in report:
            actual = {r['customer_id']: r for r in report[LTV]}
            self.assertEqual(set(actual), set(customers))
            for customer, group in customers.items():
                self.assertEqual(actual[customer]['order_count'], len(group))
                self.assertEqual(actual[customer]['lifetime_value_cents'], gross(group))
                self.assertEqual(actual[customer]['last_order_at'],
                                 max(r['created_at'] for r in group))

    def test_mixed_currency_import_and_reopen(self):
        initial = self.snapshot()
        state = self.import_orders()
        self.assertEqual(len(state[STAGE]), len(initial[STAGE]) + 3)
        self.assertEqual({r['order_id']: r['currency'] for r in state[STAGE]
                          if r['order_id'].startswith('QA-')},
                         {'QA-USD': 'USD', 'QA-EUR': 'EUR', 'QA-GBP': 'GBP'})
        self.assertEqual(state[KPI]['total_gmv_cents'], initial[KPI]['total_gmv_cents'] + 10000)
        self.assertEqual(state[KPI]['total_orders'], initial[KPI]['total_orders'] + 1)
        self.assert_reporting(state, state[STAGE])
        self.assert_reporting(self.reopen(state), state[STAGE])

    def test_invalid_schema_and_null_price_are_independently_excluded(self):
        content = (HEADER + order('QA-INVALID', 'QA-INVALID-CUSTOMER', price=470000) +
                   order('QA-NULL', 'QA-NULL-CUSTOMER', day='2024-01-17'))
        storage.ingest_orders_csv(self.conn, content, 'QA-INVALID-BATCH')
        with self.conn:
            self.conn.execute("UPDATE stg_orders_validated SET schema_valid=0 WHERE order_id='QA-INVALID'")
            self.conn.execute("UPDATE stg_orders_validated SET unit_price_cents=NULL WHERE order_id='QA-NULL'")
            storage.rebuild_marts(self.conn)
        state = self.snapshot()
        affected = {r['order_id']: (r['schema_valid'], r['unit_price_cents'])
                    for r in state[STAGE] if r['batch_id'] == 'QA-INVALID-BATCH'}
        self.assertEqual(affected, {'QA-INVALID': (0, 470000), 'QA-NULL': (1, None)})
        self.assert_reporting(state, state[STAGE])
        self.reopen(state)

    def test_empty_verified_population(self):
        self.import_orders()
        with self.conn:
            self.conn.execute("UPDATE stg_orders_validated SET schema_valid=0 WHERE currency='USD'")
            storage.rebuild_marts(self.conn)
        state = self.snapshot()
        self.assertTrue(state[STAGE])
        self.assert_reporting(state, state[STAGE])
        self.reopen(state)

    def schema_roundtrip(self, mixed):
        original = self.import_orders(mixed)
        original_rows = {r['stg_id']: r for r in original[STAGE]}
        storage.inject_fault(self.conn, 'schema_drift')
        broken = self.snapshot()
        affected = [r for r in broken[STAGE] if r['schema_valid'] == 0]
        self.assertTrue(affected)
        batches = {r['batch_id'] for r in affected}
        self.assertEqual(len(batches), 1, batches)
        batch = next(iter(batches))
        self.assertTrue(batch.strip())
        ids = {r['order_id'] for r in affected}
        self.assertEqual(len(ids), len(affected))
        for row in affected:
            prior = original_rows[row['stg_id']]
            self.assertEqual(prior['currency'], 'USD')
            self.assertEqual(prior['schema_valid'], 1)
            self.assertIsNone(row['unit_price_cents'])
            sources = [r for r in broken[RAW] if r['batch_id'] == batch and
                       r['order_id'] == row['order_id']]
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0]['legacy_currency_code'], 'USD')
            self.assertTrue(sources[0]['legacy_price_usd'])
        self.assert_reporting(broken, broken[STAGE])
        result = monitoring.run_monitoring_pass(self.conn)
        incidents = [i for i in result['detected_incidents'] if i['fault_type'] == 'schema_drift']
        self.assertEqual(len(incidents), 1)
        incident = incidents[0]
        self.assertEqual(incident['evidence']['batch_id'], batch)
        self.assertCountEqual(incident['evidence']['order_ids'], ids)
        template = 'normalize_schema_drift_v2'
        self.assertEqual(incident['recommended_template_id'], template)
        identifier = incident['incident_id']
        receipt = remediation.dry_run_remediation(self.conn, identifier, template)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        self.assertEqual(receipt['revision'], broken['revision'])
        self.assertCountEqual([(t['batch_id'], t['order_id']) for t in receipt['targets']],
                              [(batch, oid) for oid in ids])
        self.assert_reporting(receipt['before'], broken[STAGE])
        self.assert_reporting(receipt['after'], original[STAGE])
        sandboxed = self.snapshot()
        for key in (RAW, STAGE, DAILY, LTV, KPI, 'revision'):
            self.assertEqual(sandboxed[key], broken[key], key)
        applied = remediation.apply_remediation(self.conn, identifier, template, receipt['revision'])
        self.assertEqual(applied['status'], 'resolved')
        self.assertTrue(applied['post_checks'])
        self.assertTrue(all(c['status'] == 'pass' for c in applied['post_checks']))
        self.assertTrue(monitoring.run_monitoring_pass(self.conn)['healthy'])
        fixed = self.snapshot()
        self.assertEqual(fixed['revision'], broken['revision'] + 1)
        self.assertEqual(fixed[RAW], broken[RAW])
        self.assertEqual(len(fixed[STAGE]), len(original_rows))
        for row in fixed[STAGE]:
            prior = original_rows[row['stg_id']]
            for key, value in prior.items():
                if key != 'validation_note' or row['order_id'] not in ids:
                    self.assertEqual(row[key], value, (row['order_id'], key))
        self.assert_reporting(fixed, original[STAGE])
        self.assertEqual(fixed[DAILY], original[DAILY])
        self.assertEqual(fixed[LTV], original[LTV])
        restored = self.reopen(fixed)
        saved = next(i for i in restored['incidents'] if i['incident_id'] == identifier)
        self.assertEqual(saved['status'], 'resolved')
        self.assertEqual(saved['evidence'], incident['evidence'])
        with self.assertRaises(remediation.RemediationConflictError) as caught:
            remediation.apply_remediation(self.conn, identifier, template, receipt['revision'])
        self.assertEqual(caught.exception.code, 'DUPLICATE_APPROVAL')
        self.assertEqual(self.snapshot()[STAGE], fixed[STAGE])

    def test_schema_recovery_after_single_usd_import(self):
        self.schema_roundtrip(False)

    def test_schema_recovery_after_usd_and_foreign_imports(self):
        self.schema_roundtrip(True)

    def test_missing_days_scoped_across_quarantine_and_rebuild(self):
        original = self.import_orders()
        populated = '2024-01-15'
        absent = '2023-12-01'
        self.assertNotIn(absent, {r['day'] for r in original[DAILY]})
        with self.conn:
            self.conn.executemany(
                'INSERT INTO expected_batches (batch_id, expected_by, expected_min_rows, '
                'delivered_rows, source_status, resolution_state) VALUES (?, ?, 10, 0, ?, ?)',
                [('QA-MISSING', absent + 'T09:00:00Z', 'missing', 'open'),
                 ('QA-QUARANTINED', populated + 'T09:00:00Z', 'missing',
                  'quarantined_missing_source')])
            storage.rebuild_marts(self.conn)
            storage.bump_revision(self.conn)
        days = {populated, absent}
        broken = self.snapshot()
        self.assert_reporting(broken, original[STAGE], days)
        result = monitoring.run_monitoring_pass(self.conn)
        incident = next(i for i in result['detected_incidents'] if i['fault_type'] == 'missing_batch')
        self.assertEqual(incident['evidence']['batch_id'], 'QA-MISSING')
        template = 'quarantine_missing_source_batch'
        receipt = remediation.dry_run_remediation(self.conn, incident['incident_id'], template)
        self.assertTrue(receipt['valid_for_approval'], receipt['blocked_reason'])
        self.assert_reporting(receipt['after'], original[STAGE], days)
        remediation.apply_remediation(self.conn, incident['incident_id'], template, receipt['revision'])
        repaired = self.snapshot()
        self.assertEqual(repaired[DAILY], broken[DAILY])
        with self.conn:
            storage.rebuild_marts(self.conn)
        rebuilt = self.snapshot()
        self.assert_reporting(rebuilt, original[STAGE], days)
        for key in (RAW, STAGE, LTV):
            self.assertEqual(rebuilt[key], original[key])
        self.assertEqual(rebuilt[DAILY], repaired[DAILY])
        self.reopen(rebuilt)

    def test_repeated_maximum_imports_bound_sqlite_work_and_preserve_uniqueness(self):
        initial = self.snapshot()
        expected_ids = {r['order_id'] for r in initial[STAGE]}
        for batch in range(3):
            identifiers = [f'QA-BULK-{batch}-{n:04d}' for n in range(2000)]
            content = HEADER + ''.join(order(oid, 'QA-BULK-CUSTOMER') for oid in identifiers)
            self.assertLess(len(content.encode('utf-8')), 512 * 1024)
            ticks = 0

            def progress():
                nonlocal ticks
                ticks += 1
                return 0

            # Count VM work across the whole import without timing the host.
            self.conn.set_progress_handler(progress, 1000)
            try:
                result = storage.ingest_orders_csv(self.conn, content, f'QA-BULK-{batch}')
            finally:
                self.conn.set_progress_handler(None, 0)
            self.assertEqual(result['rows_ingested'], 2000)
            self.assertLess(ticks, 8000, f'Batch {batch} used about {ticks * 1000} SQLite instructions')
            expected_ids.update(identifiers)
            state = self.snapshot()
            for table in (RAW, STAGE):
                self.assertCountEqual([r['order_id'] for r in state[table]], expected_ids)
            self.assertEqual(state['metrics']['csv_rows_ingested'], 2000 * (batch + 1))
            self.assert_reporting(state, state[STAGE])
        self.reopen(state)
        with self.conn:
            self.conn.execute('DELETE FROM stg_orders_validated WHERE order_id = ?',
                              ('QA-BULK-0-0000',))
            storage.rebuild_marts(self.conn)
        before = self.snapshot()
        content = HEADER + order('QA-UNCOMMITTED', 'QA-NEW') + order('QA-BULK-0-0000', 'QA-OLD')
        with self.assertRaises(storage.CSVValidationError) as caught:
            storage.ingest_orders_csv(self.conn, content, 'QA-RAW-REPLAY')
        self.assertTrue(any(e['row'] == 3 for e in caught.exception.errors))
        after = self.snapshot()
        for key in (RAW, STAGE, DAILY, LTV, KPI, 'expected_batches', 'revision'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after['metrics']['rejected_inputs'], before['metrics']['rejected_inputs'] + 1)


if __name__ == '__main__':
    unittest.main()
