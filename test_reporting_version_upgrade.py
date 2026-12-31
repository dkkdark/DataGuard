import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from dataguard import monitoring, server, storage


DAILY = 'mart_daily_revenue'
LTV = 'mart_customer_ltv'
KPI = 'exec_finance_kpi'
DAY = '2024-02-14'
BATCH = 'QA-UPGRADE-PARTIAL'
HEADER = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at\n'
RETAINED = (
    'historical_runs', 'raw_orders_ingest', 'expected_batches',
    'stg_orders_validated', 'quarantined_orders', 'incidents',
    'check_results', 'audit_events', 'metrics_counters',
)


class ReportingVersionUpgradeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'upgrade.db'

    def version(self, conn):
        row = conn.execute(
            "SELECT value FROM pipeline_meta WHERE key='reporting_version'"
        ).fetchone()
        return row[0] if row else None

    def persisted(self, conn):
        tables = RETAINED + (DAILY, LTV, KPI, 'pipeline_meta')
        return {table: [tuple(row) for row in conn.execute(
            f'SELECT * FROM {table} ORDER BY 1')]
                for table in tables}

    def legacy(self, version='3'):
        with closing(storage.init_db(self.path)) as conn:
            csv_text = HEADER + (
                'QA-UPGRADE-USD,QA-CUSTOMER,SKU-7,3,1799,USD,paid,'
                '2024-02-14T12:00:00Z\n')
            storage.ingest_orders_csv(conn, csv_text, BATCH)
            baseline = storage.get_pipeline_snapshot(conn)
            self.assertEqual(baseline[KPI]['health_flag'], 'healthy')
            self.assertEqual(baseline[KPI]['total_orders'], 151)
            with conn:
                conn.execute('''UPDATE expected_batches
                    SET expected_by=?, expected_min_rows=10, delivered_rows=1,
                        source_status='partial', resolution_state='open'
                    WHERE batch_id=?''', ('2024-02-15T00:30:00+02:00', BATCH))
                storage.bump_revision(conn)
            monitoring.run_monitoring_pass(conn)
            with conn:
                # Preserve a historical receipt alongside real monitoring evidence.
                conn.execute('''INSERT INTO incidents
                    (incident_id, created_at, updated_at, status, severity,
                     fault_type, title, root_cause_node, impacted_nodes_json,
                     detection_revision, resolved_revision, recommended_template_id,
                     evidence_json, ml_diagnosis_json, dry_run_receipt_json,
                     resolution_summary)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    ('QA-ARCHIVED', '2024-01-01T10:00:00Z', '2024-01-01T11:00:00Z',
                     'resolved', 'critical', 'schema_drift', 'Archived schema drift',
                     'raw_orders_ingest', json.dumps(['stg_orders_validated']), 1, 2,
                     'normalize_schema_drift_v2',
                     json.dumps({'batch_id': 'ARCHIVE', 'order_ids': ['ARCH-1'],
                                 'sample_rows': [{'legacy_price_usd': '19.99'}]}),
                     json.dumps({'predicted_class': 'schema_drift', 'confidence': .82}),
                     json.dumps({'incident_id': 'QA-ARCHIVED', 'revision': 1,
                                 'valid_for_approval': True, 'targets': [{'stg_id': 77}]}),
                     'Archived recovery'))
                conn.execute('''INSERT INTO audit_events
                    (created_at, revision, event_type, actor, incident_id, summary, details_json)
                    VALUES (?, 2, 'repair_applied', 'local_user', 'QA-ARCHIVED', ?, ?)''',
                    ('2024-01-01T11:00:00Z', 'Archived recovery',
                     json.dumps({'validated_revision': 1, 'order_ids': ['ARCH-1']})))
                conn.execute("UPDATE metrics_counters SET metric_value=7 WHERE metric_key='false_repairs_blocked'")
                conn.execute("UPDATE mart_daily_revenue SET completeness_status='complete'")
                conn.execute("UPDATE exec_finance_kpi SET health_flag='healthy', updated_at='2024-02-16T00:00:00Z'")
                if version is None:
                    conn.execute("DELETE FROM pipeline_meta WHERE key='reporting_version'")
                else:
                    conn.execute("UPDATE pipeline_meta SET value=? WHERE key='reporting_version'", (version,))
            self.assertEqual(self.version(conn), version)
            state = storage.get_pipeline_snapshot(conn)
            self.assertTrue(state['check_results'])
            latest = conn.execute('SELECT revision FROM check_results ORDER BY rowid DESC LIMIT 1').fetchone()
            self.assertEqual(latest[0], state['revision'])
            self.assertEqual(state[KPI]['health_flag'], 'healthy')
            self.assertEqual(state[DAILY], baseline[DAILY])
            self.assertEqual(state[LTV], baseline[LTV])
            self.assertEqual(state['metrics']['false_repairs_blocked'], 7)
            return self.persisted(conn), state

    def assert_retained(self, conn, original):
        current = self.persisted(conn)
        for table in RETAINED:
            self.assertEqual(current[table], original[table], table)
        expected_meta = dict(original['pipeline_meta'])
        expected_meta['reporting_version'] = '4'
        self.assertEqual(dict(current['pipeline_meta']), expected_meta)
        self.assertEqual(self.version(conn), '4')

    def assert_upgraded(self, state, old):
        for key in ('revision', 'meta', 'historical_runs', 'raw_orders_ingest',
                    'stg_orders_validated', 'expected_batches', 'quarantined_orders',
                    'incidents', 'audit_events', 'metrics', LTV):
            self.assertEqual(state[key], old[key], key)
        self.assertCountEqual(state['check_results'], old['check_results'])
        expected_days = [dict(row, completeness_status=(
            'incomplete' if row['day'] == DAY else 'complete')) for row in old[DAILY]]
        self.assertEqual(state[DAILY], expected_days)
        affected = next(row for row in state[DAILY] if row['day'] == DAY)
        self.assertEqual(affected['order_count'], 1)
        self.assertEqual(affected['gross_revenue_cents'], 5397)
        self.assertEqual(affected['completeness_status'], 'incomplete')
        expected_kpi = dict(old[KPI], health_flag='incomplete')
        expected_kpi.pop('updated_at')
        actual_kpi = dict(state[KPI])
        self.assertTrue(actual_kpi.pop('updated_at'))
        self.assertEqual(actual_kpi, expected_kpi)
        verified = [row for row in old['stg_orders_validated']
                    if row['schema_valid'] == 1 and row['currency'] == 'USD'
                    and row['unit_price_cents'] is not None]
        gross = sum(row['quantity'] * row['unit_price_cents'] for row in verified)
        self.assertEqual(actual_kpi['total_orders'], len(verified))
        self.assertEqual(actual_kpi['total_gmv_cents'], gross)
        self.assertEqual(sum(r['gross_revenue_cents'] for r in state[DAILY]), gross)
        self.assertEqual(sum(r['lifetime_value_cents'] for r in state[LTV]), gross)
        archived = next(i for i in state['incidents'] if i['incident_id'] == 'QA-ARCHIVED')
        self.assertEqual(archived['evidence']['order_ids'], ['ARCH-1'])
        self.assertEqual(archived['dry_run_receipt']['targets'], [{'stg_id': 77}])
        self.assertEqual(archived['ml_diagnosis']['confidence'], .82)

    def http_state(self):
        with server.DataGuardServer(('127.0.0.1', 0), self.path) as app:
            thread = threading.Thread(target=app.serve_forever, kwargs={'poll_interval': .02})
            thread.start()
            try:
                with closing(HTTPConnection('127.0.0.1', app.server_port, timeout=5)) as client:
                    client.request('GET', '/api/state')
                    response = client.getresponse()
                    body = response.read()
                    self.assertEqual(response.status, 200, body[:500])
                    return json.loads(body)
            finally:
                app.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())

    def test_new_database_records_version_four_and_healthy_seed(self):
        with closing(storage.init_db(self.path)) as conn:
            self.assertEqual(self.version(conn), '4')
            state = storage.get_pipeline_snapshot(conn)
            self.assertEqual(state[KPI]['total_orders'], 150)
            self.assertEqual(state[KPI]['health_flag'], 'healthy')
            self.assertTrue(all(r['completeness_status'] == 'complete' for r in state[DAILY]))
            initial = self.persisted(conn)
        with closing(storage.init_db(self.path)) as conn:
            self.assertEqual(self.persisted(conn), initial)

    def test_version_three_upgrade_and_repeated_initialization(self):
        original, old = self.legacy()
        with closing(storage.init_db(self.path)) as conn:
            self.assert_retained(conn, original)
            self.assert_upgraded(storage.get_pipeline_snapshot(conn), old)
            upgraded = self.persisted(conn)
            # Detect redundant rebuilds even when timestamps have second precision.
            conn.execute('''CREATE TRIGGER forbid_repeat_rebuild
                BEFORE DELETE ON mart_daily_revenue BEGIN
                SELECT RAISE(ABORT, 'unexpected repeat rebuild'); END''')
            conn.commit()
        with closing(storage.init_db(self.path)) as conn:
            self.assertEqual(self.persisted(conn), upgraded)
        self.assert_upgraded(self.http_state(), old)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(self.persisted(conn), upgraded)

    def test_server_first_start_migrates_even_with_current_monitoring_revision(self):
        original, old = self.legacy()
        self.assert_upgraded(self.http_state(), old)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assert_retained(conn, original)
            upgraded = self.persisted(conn)
        self.assert_upgraded(self.http_state(), old)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(self.persisted(conn), upgraded)

    def test_older_and_unmarked_databases_rebuild_all_reports(self):
        for version in (None, '1', '2'):
            with self.subTest(version=version):
                self.path = self.path.parent / f'legacy-{version}.db'
                original, old = self.legacy(version)
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute('DELETE FROM mart_customer_ltv')
                    conn.execute('UPDATE mart_daily_revenue SET gross_revenue_cents=-1')
                    conn.execute('UPDATE exec_finance_kpi SET total_orders=-1, total_gmv_cents=-1')
                with closing(storage.init_db(self.path)) as conn:
                    self.assert_retained(conn, original)
                    self.assert_upgraded(storage.get_pipeline_snapshot(conn), old)

    def test_failed_late_rebuild_rolls_back_and_can_retry(self):
        original, old = self.legacy()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('''CREATE TRIGGER fail_kpi_insert
                BEFORE INSERT ON exec_finance_kpi BEGIN
                SELECT RAISE(ABORT, 'forced KPI rebuild failure'); END''')
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'forced KPI rebuild failure'):
            with closing(storage.init_db(self.path)):
                pass
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(self.version(conn), '3')
            self.assertEqual(self.persisted(conn), original)
            conn.execute('DROP TRIGGER fail_kpi_insert')
        with closing(storage.init_db(self.path)) as conn:
            self.assert_retained(conn, original)
            self.assert_upgraded(storage.get_pipeline_snapshot(conn), old)

    def test_marker_write_failure_cannot_commit_rebuilt_reports(self):
        original, _ = self.legacy()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            for operation in ('INSERT', 'UPDATE'):
                conn.execute(f'''CREATE TRIGGER fail_marker_{operation}
                    BEFORE {operation} ON pipeline_meta
                    WHEN NEW.key='reporting_version' AND NEW.value='4'
                    BEGIN SELECT RAISE(ABORT, 'forced marker failure'); END''')
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'forced marker failure'):
            with closing(storage.init_db(self.path)):
                pass
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(self.version(conn), '3')
            self.assertEqual(self.persisted(conn), original)


if __name__ == '__main__':
    unittest.main()
