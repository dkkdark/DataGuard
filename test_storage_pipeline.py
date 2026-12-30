import csv
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dataguard import storage


TABLES = {
    'pipeline_meta', 'historical_runs', 'raw_orders_ingest',
    'expected_batches', 'stg_orders_validated', 'quarantined_orders',
    'mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi',
    'incidents', 'check_results', 'audit_events', 'metrics_counters',
}

HEADERS = (
    'order_id', 'customer_id', 'sku', 'quantity', 'unit_price_cents',
    'currency', 'status', 'created_at',
)


class StoragePipelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'pipeline.db')
        self.initialize()
        self.connect()
        self.addCleanup(self.close)

    def initialize(self):
        result = storage.init_db(self.path)
        if isinstance(result, sqlite3.Connection):
            result.close()

    def connect(self):
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row

    def close(self):
        self.conn.close()

    def reopen(self, initialize=False):
        self.conn.commit()
        self.close()
        if initialize:
            self.initialize()
        self.connect()

    def scalar(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()[0]

    def rows(self, table):
        self.assertIn(table, TABLES)
        return [tuple(row) for row in self.conn.execute(
            'SELECT * FROM ' + table + ' ORDER BY rowid'
        )]

    def metric(self, key):
        row = self.conn.execute(
            'SELECT metric_value FROM metrics_counters WHERE metric_key = ?',
            (key,),
        ).fetchone()
        self.assertIsNotNone(row, key)
        return row[0]

    def revision(self):
        revision = storage.get_revision(self.conn)
        self.assertIsInstance(revision, int)
        self.assertEqual(revision, int(self.scalar(
            "SELECT value FROM pipeline_meta WHERE key = 'data_revision'"
        )))
        return revision

    def data_state(self):
        return {name: self.rows(name) for name in (
            'historical_runs', 'raw_orders_ingest', 'expected_batches',
            'stg_orders_validated', 'quarantined_orders',
            'mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi',
        )}

    def revenue(self):
        return self.scalar(
            'SELECT SUM(gross_revenue_cents) FROM mart_daily_revenue'
        )

    def assert_healthy_seed(self):
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM historical_runs'), 16)
        self.assertEqual(self.scalar(
            'SELECT COUNT(*) FROM historical_runs WHERE row_count <= 0 '
            'OR gross_revenue_cents <= 0 OR duplicate_count != 0 '
            'OR null_violation_count != 0 OR schema_drift_count != 0'
        ), 0)
        count = self.scalar('SELECT COUNT(*) FROM stg_orders_validated')
        self.assertGreaterEqual(count, 120)
        self.assertEqual(self.scalar(
            'SELECT COUNT(DISTINCT batch_id) FROM stg_orders_validated'
        ), 3)
        self.assertEqual(self.scalar(
            'SELECT COUNT(DISTINCT order_id) FROM stg_orders_validated'
        ), count)
        self.assertEqual(self.scalar(
            'SELECT COUNT(*) FROM stg_orders_validated WHERE quantity IS NULL '
            'OR quantity <= 0 OR unit_price_cents IS NULL '
            'OR unit_price_cents NOT BETWEEN 1 AND 500000 '
            'OR schema_valid IS NOT 1'
        ), 0)
        self.assertGreaterEqual(self.scalar(
            'SELECT COUNT(*) FROM raw_orders_ingest'
        ), count)
        self.assertGreater(self.scalar('SELECT COUNT(*) FROM mart_daily_revenue'), 0)
        self.assertGreater(self.scalar('SELECT COUNT(*) FROM mart_customer_ltv'), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM exec_finance_kpi'), 1)
        self.assertGreater(self.revenue(), 0)
        self.assertEqual(self.scalar(
            'SELECT total_gmv_cents FROM exec_finance_kpi'
        ), self.revenue())
        self.assertEqual(self.scalar(
            'SELECT SUM(lifetime_value_cents) FROM mart_customer_ltv'
        ), self.revenue())

    def test_initialization_wal_schema_and_snapshot(self):
        tables = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        self.assertFalse(TABLES - tables, TABLES - tables)
        self.assertEqual(self.scalar('PRAGMA journal_mode').lower(), 'wal')
        self.assertEqual(self.revision(), 1)
        self.assert_healthy_seed()
        snapshot = storage.get_pipeline_snapshot(self.conn)
        self.assertEqual(snapshot['revision'], 1)
        self.assertIsInstance(snapshot['meta']['clock_offset_minutes'], int)
        self.assertIs(snapshot['meta']['ollama_enabled'], False)
        for table in TABLES - {'pipeline_meta', 'metrics_counters', 'exec_finance_kpi'}:
            with self.subTest(table=table):
                self.assertIsInstance(snapshot[table], list)
                self.assertEqual(len(snapshot[table]), len(self.rows(table)))
        self.assertIsInstance(snapshot['exec_finance_kpi'], dict)
        self.assertEqual(snapshot['exec_finance_kpi']['total_gmv_cents'], self.revenue())
        for key in ('faults_injected', 'monitoring_runs', 'incidents_opened',
                    'incidents_resolved', 'dry_runs_executed', 'false_repairs_blocked',
                    'stale_approvals_refused', 'duplicate_approvals_refused',
                    'rejected_inputs', 'csv_rows_ingested'):
            self.assertEqual(snapshot['metrics'][key], self.metric(key))

    def test_reinitialization_preserves_mutated_database(self):
        self.inject('duplicate_ids')
        before = {table: self.rows(table) for table in TABLES}
        self.reopen(initialize=True)
        self.assertEqual({table: self.rows(table) for table in TABLES}, before)
        self.assertEqual(self.scalar('PRAGMA journal_mode').lower(), 'wal')

    def inject(self, fault):
        revision = self.revision()
        count = self.metric('faults_injected')
        last_event = self.scalar('SELECT COALESCE(MAX(event_id), 0) FROM audit_events')
        history = self.rows('historical_runs')
        storage.inject_fault(self.conn, fault)
        self.assertEqual(self.revision(), revision + 1)
        self.assertEqual(self.metric('faults_injected'), count + 1)
        self.assertGreater(self.scalar(
            'SELECT COUNT(*) FROM audit_events WHERE event_id > ? AND revision = ?',
            (last_event, revision + 1),
        ), 0)
        self.assertEqual(self.rows('historical_runs'), history)

    def test_schema_drift_links_legacy_source_to_null_staging_price(self):
        before = self.revenue()
        self.inject('schema_drift')
        self.assertGreater(self.scalar(
            'SELECT COUNT(*) FROM raw_orders_ingest r '
            'JOIN stg_orders_validated s ON r.order_id = s.order_id '
            'AND r.batch_id = s.batch_id WHERE r.legacy_price_usd IS NOT NULL '
            "AND TRIM(r.legacy_price_usd) != '' AND s.unit_price_cents IS NULL"
        ), 0)
        self.assertLess(self.revenue(), before)

    def test_duplicates_inflate_daily_revenue(self):
        before = self.revenue()
        self.inject('duplicate_ids')
        self.assertGreater(self.scalar(
            'SELECT COUNT(*) - COUNT(DISTINCT order_id) FROM stg_orders_validated'
        ), 0)
        self.assertGreater(self.revenue(), before)
        self.assertGreater(self.scalar(
            'SELECT COUNT(*) FROM mart_daily_revenue WHERE order_count > distinct_orders'
        ), 0)
        self.assertEqual(self.scalar(
            'SELECT total_gmv_cents FROM exec_finance_kpi'
        ), self.revenue())

    def test_missing_batch_has_no_fabricated_orders(self):
        self.inject('missing_batch')
        missing = self.conn.execute(
            "SELECT batch_id FROM expected_batches WHERE resolution_state = 'open' "
            'AND delivered_rows = 0 AND expected_min_rows > 0'
        ).fetchall()
        self.assertTrue(missing)
        for row in missing:
            for table in ('raw_orders_ingest', 'stg_orders_validated'):
                self.assertEqual(self.scalar(
                    'SELECT COUNT(*) FROM ' + table + ' WHERE batch_id = ?', (row[0],)
                ), 0)

    def test_unusual_revenue_changes_mart_and_exposes_outlier(self):
        before = self.revenue()
        self.inject('unusual_revenue')
        self.assertGreater(self.scalar(
            'SELECT COUNT(*) FROM stg_orders_validated '
            'WHERE unit_price_cents > 500000 OR unit_price_cents < 0'
        ), 0)
        self.assertNotEqual(self.revenue(), before)
        self.assertEqual(self.scalar(
            'SELECT total_gmv_cents FROM exec_finance_kpi'
        ), self.revenue())

    def test_unknown_fault_cannot_mutate_pipeline(self):
        before = self.data_state()
        revision = self.revision()
        count = self.metric('faults_injected')
        with self.assertRaises(ValueError):
            storage.inject_fault(self.conn, 'drop_table')
        self.assertEqual(self.data_state(), before)
        self.assertEqual(self.revision(), revision)
        self.assertEqual(self.metric('faults_injected'), count)

    def csv_text(self, changes=None, headers=HEADERS):
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(headers)
        for index in (1, 2):
            row = dict(zip(HEADERS, (
                'QA-ORDER-' + str(index), 'QA-CUSTOMER', 'QA-SKU',
                str(index), '1250', 'USD', 'paid',
                '2026-01-15T10:00:00Z',
            )))
            if index == 2 and changes:
                row.update(changes)
            writer.writerow([row[key] for key in headers])
        return output.getvalue()

    def test_csv_ingest_updates_source_staging_marts_and_metrics(self):
        revision = self.revision()
        before = self.revenue()
        count = self.metric('csv_rows_ingested')
        storage.ingest_orders_csv(self.conn, self.csv_text(), batch_id='QA-BATCH')
        self.assertEqual(self.revision(), revision + 1)
        self.assertEqual(self.metric('csv_rows_ingested'), count + 2)
        for table in ('raw_orders_ingest', 'stg_orders_validated'):
            self.assertEqual(self.scalar(
                'SELECT COUNT(*) FROM ' + table + ' WHERE batch_id = ?', ('QA-BATCH',)
            ), 2)
        self.assertEqual(self.revenue(), before + 3750)
        self.assertEqual(self.scalar(
            'SELECT total_gmv_cents FROM exec_finance_kpi'
        ), before + 3750)
        self.assertEqual(self.scalar(
            'SELECT lifetime_value_cents FROM mart_customer_ltv WHERE customer_id = ?',
            ('QA-CUSTOMER',),
        ), 3750)
        self.reopen()
        self.assertEqual(self.revenue(), before + 3750)
        self.assertEqual(self.metric('csv_rows_ingested'), count + 2)

    def assert_rejected_csv(self, content):
        before = self.data_state()
        revision = self.revision()
        rejected = self.metric('rejected_inputs')
        ingested = self.metric('csv_rows_ingested')
        with self.assertRaises(storage.CSVValidationError) as caught:
            storage.ingest_orders_csv(self.conn, content, batch_id='QA-REJECTED')
        self.assertIsInstance(caught.exception.errors, list)
        self.assertTrue(caught.exception.errors)
        self.assertEqual(self.data_state(), before)
        self.assertEqual(self.revision(), revision)
        self.assertEqual(self.metric('rejected_inputs'), rejected + 1)
        self.assertEqual(self.metric('csv_rows_ingested'), ingested)
        self.reopen()
        self.assertEqual(self.data_state(), before)
        self.assertEqual(self.metric('rejected_inputs'), rejected + 1)

    def test_invalid_third_line_rolls_back_valid_first_order(self):
        for field, value in (
            ('unit_price_cents', '-1'), ('unit_price_cents', '0'),
            ('unit_price_cents', '500001'), ('unit_price_cents', 'invalid'),
            ('currency', 'ZZZ'), ('quantity', '0'), ('quantity', '-1'),
            ('quantity', '1.5'), ('quantity', 'bad'),
        ):
            with self.subTest(field=field, value=value):
                self.assert_rejected_csv(self.csv_text({field: value}))

    def test_missing_required_headers_are_rejected(self):
        for missing in HEADERS:
            with self.subTest(missing=missing):
                headers = tuple(key for key in HEADERS if key != missing)
                self.assert_rejected_csv(self.csv_text(headers=headers))

    def test_malformed_third_line_is_atomic(self):
        lines = self.csv_text().splitlines()
        self.assert_rejected_csv('\n'.join(lines[:2] + ['QA-ORDER-2,too,few']) + '\n')

    def test_price_boundary_is_accepted(self):
        before = self.revenue()
        storage.ingest_orders_csv(
            self.conn, self.csv_text({'unit_price_cents': '500000'}),
            batch_id='QA-BOUNDARY',
        )
        self.assertEqual(self.revenue(), before + 1250 + 2 * 500000)

    def test_rebuild_marts_uses_actual_staging_values(self):
        before = self.revenue()
        row = self.conn.execute(
            'SELECT stg_id, quantity, customer_id FROM stg_orders_validated '
            "WHERE LOWER(status) = 'paid' ORDER BY stg_id LIMIT 1"
        ).fetchone()
        if row is None:
            storage.ingest_orders_csv(self.conn, self.csv_text(), batch_id='QA-REBUILD')
            before = self.revenue()
            row = self.conn.execute(
                'SELECT stg_id, quantity, customer_id FROM stg_orders_validated '
                "WHERE order_id = 'QA-ORDER-1'"
            ).fetchone()
        customer_before = self.scalar(
            'SELECT lifetime_value_cents FROM mart_customer_ltv WHERE customer_id = ?',
            (row['customer_id'],),
        )
        self.conn.execute(
            'UPDATE stg_orders_validated SET unit_price_cents = unit_price_cents + 7 '
            'WHERE stg_id = ?', (row['stg_id'],),
        )
        storage.rebuild_marts(self.conn)
        delta = 7 * row['quantity']
        self.assertEqual(self.revenue(), before + delta)
        self.assertEqual(self.scalar(
            'SELECT total_gmv_cents FROM exec_finance_kpi'
        ), before + delta)
        self.assertEqual(self.scalar(
            'SELECT lifetime_value_cents FROM mart_customer_ltv WHERE customer_id = ?',
            (row['customer_id'],),
        ), customer_before + delta)
        storage.rebuild_marts(self.conn)
        self.assertEqual(self.revenue(), before + delta)

    def test_runtime_options_persist_and_partial_update_preserves_other_option(self):
        revision = self.revision()
        storage.set_runtime_options(self.conn, clock_offset_minutes=180, ollama_enabled=True)
        self.assertGreater(self.revision(), revision)
        self.reopen()
        meta = storage.get_pipeline_snapshot(self.conn)['meta']
        self.assertEqual(meta['clock_offset_minutes'], 180)
        self.assertIs(meta['ollama_enabled'], True)
        storage.set_runtime_options(self.conn, ollama_enabled=False)
        self.reopen(initialize=True)
        meta = storage.get_pipeline_snapshot(self.conn)['meta']
        self.assertEqual(meta['clock_offset_minutes'], 180)
        self.assertIs(meta['ollama_enabled'], False)

    def test_reset_restores_healthy_data_and_preserves_monotonic_revision(self):
        seed_count = self.scalar('SELECT COUNT(*) FROM stg_orders_validated')
        storage.ingest_orders_csv(self.conn, self.csv_text(), batch_id='QA-RESET')
        self.inject('duplicate_ids')
        revision = self.revision()
        storage.reset_pipeline(self.conn)
        reset_revision = self.revision()
        self.assertGreater(reset_revision, revision)
        self.reopen(initialize=True)
        self.assertEqual(self.revision(), reset_revision)
        self.assert_healthy_seed()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM stg_orders_validated'), seed_count)
        for table in ('raw_orders_ingest', 'stg_orders_validated', 'expected_batches'):
            self.assertEqual(self.scalar(
                'SELECT COUNT(*) FROM ' + table + ' WHERE batch_id = ?', ('QA-RESET',)
            ), 0)


if __name__ == '__main__':
    unittest.main()
