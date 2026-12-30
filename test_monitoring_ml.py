import copy
import json
import math
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from dataguard.monitoring import evaluate_snapshot, run_monitoring_pass
from dataguard.ml_benchmark import FEATURE_NAMES, diagnose_features, run_heldout_benchmark


NOW = datetime(2026, 1, 20, 12, tzinfo=timezone.utc)
RAW = 'raw_orders_ingest'
STAGE = 'stg_orders_validated'
DOWNSTREAM = {'mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi'}
FAULTS = {
    'schema_drift': (RAW, 'normalize_schema_drift_v2'),
    'duplicate_ids': (STAGE, 'deduplicate_staging_orders'),
    'missing_batch': (RAW, 'quarantine_missing_source_batch'),
    'unusual_revenue': (STAGE, 'quarantine_revenue_outliers'),
}


def stamp(minutes=0):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def snapshot():
    history = []
    for i in range(16):
        revenue = 10000 + (i % 5 - 2) * 100
        history.append(dict(run_id='run-%02d' % i, run_ts=stamp((i - 16) * 1440),
                            batch_id='past-%02d' % i, row_count=4,
                            gross_revenue_cents=revenue, avg_order_cents=revenue / 4,
                            duplicate_count=0, null_violation_count=0,
                            schema_drift_count=0, freshness_lag_minutes=10,
                            status='healthy'))
    raw, staged, customers = [], [], []
    for i in range(4):
        order = 'ORD-%03d' % i
        customer = 'C-%03d' % i
        raw.append(dict(raw_id=i + 1, batch_id='live', order_id=order,
                        legacy_price_usd=None, legacy_currency_code=None,
                        payload_json='{}', schema_version='v2', ingested_at=stamp(-10)))
        staged.append(dict(stg_id=i + 1, batch_id='live', order_id=order,
                           customer_id=customer, sku='SKU-%d' % i, quantity=1,
                           unit_price_cents=2500, currency='USD', status='paid',
                           created_at=stamp(-15), schema_valid=1, validation_note=''))
        customers.append(dict(customer_id=customer, order_count=1,
                              lifetime_value_cents=2500, last_order_at=stamp(-15)))
    return dict(revision=7, meta=dict(clock_offset_minutes=0, ollama_enabled=False),
                historical_runs=history, raw_orders_ingest=raw,
                expected_batches=[dict(batch_id='live', expected_by=stamp(-5),
                                       expected_min_rows=4, delivered_rows=4,
                                       source_status='delivered', resolution_state='open')],
                stg_orders_validated=staged, quarantined_orders=[],
                mart_daily_revenue=[dict(day=NOW.date().isoformat(), order_count=4,
                                         distinct_orders=4, gross_revenue_cents=10000,
                                         avg_order_cents=2500, completeness_status='complete')],
                mart_customer_ltv=customers,
                exec_finance_kpi=dict(kpi_id='current', total_orders=4,
                                      total_gmv_cents=10000, avg_order_value_cents=2500,
                                      active_customers=4, health_flag='healthy', updated_at=stamp(-5)),
                incidents=[], check_results=[], audit_events=[],
                metrics={k: 0 for k in ('faults_injected', 'monitoring_runs',
                         'incidents_opened', 'incidents_resolved', 'dry_runs_executed',
                         'false_repairs_blocked', 'stale_approvals_refused',
                         'duplicate_approvals_refused', 'rejected_inputs', 'csv_rows_ingested')})


def set_revenue(data, price):
    data[STAGE][0]['unit_price_cents'] = price
    total = price + 7500
    data['mart_daily_revenue'][0].update(gross_revenue_cents=total, avg_order_cents=total / 4)
    data['mart_customer_ltv'][0]['lifetime_value_cents'] = price
    data['exec_finance_kpi'].update(total_gmv_cents=total, avg_order_value_cents=total / 4)


def broken(fault):
    data = snapshot()
    if fault == 'schema_drift':
        data[RAW][0].update(legacy_price_usd='25.00', legacy_currency_code='USD',
                            schema_version='v1', payload_json=json.dumps({'legacy_price_usd': '25.00'}))
        data[STAGE][0].update(unit_price_cents=None, schema_valid=0,
                              validation_note='missing unit_price_cents')
    elif fault == 'duplicate_ids':
        data[STAGE].append(dict(data[STAGE][0], stg_id=5))
        data[RAW].append(dict(data[RAW][0], raw_id=5))
        data['expected_batches'][0]['delivered_rows'] = 5
    elif fault == 'missing_batch':
        data['expected_batches'].append(dict(batch_id='missing-42', expected_by=stamp(-30),
                                             expected_min_rows=4, delivered_rows=0,
                                             source_status='missing', resolution_state='open'))
    elif fault == 'unusual_revenue':
        set_revenue(data, 500001)
    else:
        raise ValueError(fault)
    return data


def evaluate(data, minutes=0, **kwargs):
    return evaluate_snapshot(data, as_of=stamp(minutes), **kwargs)


def normalized(value):
    return str(value).lower().replace('-', '_').replace(' ', '_')


def check_matches(check, kind):
    name = normalized(check['check_name'])
    aliases = {'schema_drift': ('schema',), 'duplicate_ids': ('duplicate', 'unique'),
               'missing_batch': ('batch', 'completeness', 'delivery'),
               'unusual_revenue': ('revenue', 'price', 'gmv', 'outlier'),
               'freshness': ('freshness', 'ingestion_lag'),
               'mad': ('mad', 'median_absolute_deviation'),
               'z_score': ('z_score', 'zscore', 'standard_score')}
    return any(alias in name for alias in aliases[kind])


def incident_for(result, fault):
    matches = [item for item in result['detected_incidents'] if item['fault_type'] == fault]
    if len(matches) != 1:
        raise AssertionError('Expected one %s incident, got %r' % (fault, matches))
    return matches[0]


# Isolated database fixture mirrors the public storage schema.
DDL = '''
CREATE TABLE pipeline_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE historical_runs(run_id TEXT PRIMARY KEY, run_ts TEXT, batch_id TEXT, row_count INT, gross_revenue_cents INT, avg_order_cents REAL, duplicate_count INT, null_violation_count INT, schema_drift_count INT, freshness_lag_minutes REAL, status TEXT);
CREATE TABLE raw_orders_ingest(raw_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, order_id TEXT, legacy_price_usd TEXT, legacy_currency_code TEXT, payload_json TEXT, schema_version TEXT, ingested_at TEXT);
CREATE TABLE expected_batches(batch_id TEXT PRIMARY KEY, expected_by TEXT, expected_min_rows INT, delivered_rows INT, source_status TEXT, resolution_state TEXT DEFAULT 'open');
CREATE TABLE stg_orders_validated(stg_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, order_id TEXT, customer_id TEXT, sku TEXT, quantity INT, unit_price_cents INT, currency TEXT, status TEXT, created_at TEXT, schema_valid INT DEFAULT 1, validation_note TEXT DEFAULT '');
CREATE TABLE quarantined_orders(quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT, stg_id INT, batch_id TEXT, order_id TEXT, reason TEXT, row_snapshot_json TEXT, quarantined_at TEXT);
CREATE TABLE mart_daily_revenue(day TEXT PRIMARY KEY, order_count INT, distinct_orders INT, gross_revenue_cents INT, avg_order_cents REAL, completeness_status TEXT DEFAULT 'complete');
CREATE TABLE mart_customer_ltv(customer_id TEXT PRIMARY KEY, order_count INT, lifetime_value_cents INT, last_order_at TEXT);
CREATE TABLE exec_finance_kpi(kpi_id TEXT PRIMARY KEY, total_orders INT, total_gmv_cents INT, avg_order_value_cents REAL, active_customers INT, health_flag TEXT, updated_at TEXT);
CREATE TABLE incidents(incident_id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, status TEXT, severity TEXT, fault_type TEXT, title TEXT, root_cause_node TEXT, impacted_nodes_json TEXT, detection_revision INT, resolved_revision INT, recommended_template_id TEXT, evidence_json TEXT, ml_diagnosis_json TEXT, dry_run_receipt_json TEXT, resolution_summary TEXT);
CREATE TABLE check_results(check_run_id TEXT PRIMARY KEY, run_at TEXT, revision INT, check_name TEXT, category TEXT, target_node TEXT, status TEXT, observed_value TEXT, threshold_spec TEXT, details TEXT);
CREATE TABLE audit_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, revision INT, event_type TEXT, actor TEXT, incident_id TEXT, summary TEXT, details_json TEXT);
CREATE TABLE metrics_counters(metric_key TEXT PRIMARY KEY, metric_value INT);
'''


def database(data):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    conn.executemany('INSERT INTO pipeline_meta VALUES (?, ?)', [
        ('data_revision', str(data['revision'])),
        ('clock_offset_minutes', str(data['meta']['clock_offset_minutes'])),
        ('ollama_enabled', str(int(data['meta']['ollama_enabled'])))])
    conn.executemany('INSERT INTO metrics_counters VALUES (?, ?)', data['metrics'].items())
    for table in ('historical_runs', RAW, 'expected_batches', STAGE, 'mart_daily_revenue',
                  'mart_customer_ltv', 'exec_finance_kpi'):
        rows = [data[table]] if table == 'exec_finance_kpi' else data[table]
        for row in rows:
            columns = ','.join(row)
            markers = ','.join('?' for _ in row)
            conn.execute('INSERT INTO %s (%s) VALUES (%s)' % (table, columns, markers), tuple(row.values()))
    conn.commit()
    return conn


class MonitoringTests(unittest.TestCase):
    def assert_check(self, result, kind, status):
        matches = [c for c in result['checks'] if check_matches(c, kind) and c['status'] == status]
        self.assertTrue(matches, (kind, status, result['checks']))
        for check in matches:
            for field in ('check_name', 'category', 'target_node', 'observed_value', 'threshold_spec'):
                self.assertIn(field, check)
                self.assertIsNotNone(check[field])
        return matches

    def test_healthy_contracts_statistics_lineage_and_input_immutability(self):
        data = snapshot()
        original = copy.deepcopy(data)
        result = evaluate(data)
        self.assertEqual(data, original)
        self.assertIs(result['healthy'], True)
        self.assertEqual(result['detected_incidents'], [])
        self.assertTrue(result['checks'])
        self.assertTrue(all(c['status'] == 'pass' for c in result['checks']))
        for kind in (*FAULTS, 'freshness', 'mad', 'z_score'):
            self.assert_check(result, kind, 'pass')
        nodes = result['lineage']['nodes']
        self.assertEqual(len(nodes), 5)
        self.assertEqual({n['id'] for n in nodes}, {RAW, STAGE} | DOWNSTREAM)
        self.assertTrue(all(n['status'] == 'healthy' for n in nodes))
        edges = {(e['from'], e['to']) for e in result['lineage']['edges']}
        self.assertIn((RAW, STAGE), edges)
        self.assertIn((STAGE, 'mart_daily_revenue'), edges)
        self.assertIn((STAGE, 'mart_customer_ltv'), edges)
        self.assertIn(('mart_daily_revenue', 'exec_finance_kpi'), edges)

    def test_fault_specific_evidence_templates_and_blast_radius(self):
        for fault, (root, template) in FAULTS.items():
            with self.subTest(fault=fault):
                data = broken(fault)
                original = copy.deepcopy(data)
                result = evaluate(data)
                self.assertEqual(data, original)
                self.assertIs(result['healthy'], False)
                self.assert_check(result, fault, 'fail')
                item = incident_for(result, fault)
                self.assertEqual(item['root_cause_node'], root)
                self.assertEqual(item['recommended_template_id'], template)
                self.assertIsInstance(item['impacted_nodes'], list)
                expected = DOWNSTREAM | ({STAGE} if root == RAW else set())
                self.assertEqual(set(item['impacted_nodes']), expected)
                self.assertIsInstance(item['evidence'], dict)
                evidence = json.dumps(item['evidence'])
                self.assertIn('missing-42' if fault == 'missing_batch' else 'ORD-000', evidence)
                if fault == 'schema_drift':
                    self.assertIn('legacy_price_usd', evidence)
                if fault == 'unusual_revenue':
                    self.assertIn('500001', evidence)
                self.assertIsInstance(item['ml_diagnosis'], dict)
                self.assertTrue(item['ml_diagnosis'])
                statuses = {n['id']: n['status'] for n in result['lineage']['nodes']}
                self.assertEqual(statuses[root], 'root-cause')
                for node in expected:
                    self.assertEqual(statuses[node], 'impacted')
                if root == STAGE:
                    self.assertEqual(statuses[RAW], 'healthy')

    def assert_repair_scope(self, evidence, batch_id, order_ids):
        self.assertEqual(evidence['batch_id'], batch_id)
        self.assertIsInstance(evidence['order_ids'], list)
        self.assertCountEqual(evidence['order_ids'], order_ids)
        self.assertEqual(len(evidence['order_ids']), len(set(evidence['order_ids'])))

    def test_exact_repair_scope_in_snapshot_and_persisted_evidence(self):
        for fault, (_, template) in FAULTS.items():
            with self.subTest(fault=fault):
                data = broken(fault)
                batch_id = 'missing-42' if fault == 'missing_batch' else 'live'
                order_ids = [] if fault == 'missing_batch' else ['ORD-000']
                item = incident_for(evaluate(data), fault)
                self.assert_repair_scope(item['evidence'], batch_id, order_ids)
                conn = database(data)
                try:
                    result = run_monitoring_pass(conn, as_of=stamp())
                    finding = incident_for(result, fault)
                    self.assert_repair_scope(finding['evidence'], batch_id, order_ids)
                    row = conn.execute(
                        'SELECT recommended_template_id, evidence_json FROM incidents '
                        'WHERE incident_id=? AND fault_type=? AND status=?',
                        (finding['incident_id'], fault, 'open')).fetchone()
                    self.assertIsNotNone(row)
                    self.assertEqual(row['recommended_template_id'], template)
                    persisted = json.loads(row['evidence_json'])
                    self.assert_repair_scope(persisted, batch_id, order_ids)
                    self.assertEqual(persisted, finding['evidence'])
                finally:
                    conn.close()

    def expanded_fault(self, fault):
        data = broken(fault)
        expected = ['ORD-000']
        for index in range(10):
            order_id = 'AFFECTED-%02d' % index
            expected.append(order_id)
            for _ in range(2 if fault == 'duplicate_ids' else 1):
                data[RAW].append(dict(data[RAW][0], raw_id=len(data[RAW]) + 1,
                                      order_id=order_id))
                data[STAGE].append(dict(data[STAGE][0], stg_id=len(data[STAGE]) + 1,
                                        order_id=order_id))
        data['expected_batches'][0]['delivered_rows'] = len(data[RAW])
        return data, expected

    def test_repair_scope_includes_all_ids_beyond_sample_limit(self):
        for fault in ('schema_drift', 'duplicate_ids', 'unusual_revenue'):
            with self.subTest(fault=fault):
                data, expected = self.expanded_fault(fault)
                item = incident_for(evaluate(data), fault)
                self.assertEqual(item['recommended_template_id'], FAULTS[fault][1])
                evidence = item['evidence']
                self.assertTrue(evidence['sample_rows'])
                self.assertLessEqual(len(evidence['sample_rows']), 8)
                sampled = {row['order_id'] for row in evidence['sample_rows']}
                self.assertTrue(set(expected) - sampled)
                self.assert_repair_scope(evidence, 'live', expected)
                conn = database(data)
                try:
                    run_monitoring_pass(conn, as_of=stamp())
                    row = conn.execute(
                        'SELECT evidence_json, recommended_template_id FROM incidents '
                        'WHERE fault_type=? AND status=?', (fault, 'open')).fetchone()
                    self.assertIsNotNone(row)
                    self.assertEqual(row['recommended_template_id'], FAULTS[fault][1])
                    self.assert_repair_scope(json.loads(row['evidence_json']), 'live', expected)
                finally:
                    conn.close()

    def test_ambiguous_batches_withhold_repair_even_beyond_sample_limit(self):
        for fault in FAULTS:
            with self.subTest(fault=fault):
                if fault == 'missing_batch':
                    data = broken(fault)
                    data['expected_batches'].append(dict(data['expected_batches'][-1],
                                                         batch_id='missing-43'))
                else:
                    data, expected = self.expanded_fault(fault)
                    moved = 0
                    for table in (RAW, STAGE):
                        for row in data[table]:
                            if row['order_id'] == expected[-1]:
                                row['batch_id'] = 'other-batch'
                                if table == RAW:
                                    moved += 1
                    data['expected_batches'][0]['delivered_rows'] -= moved
                    data['expected_batches'].append(dict(data['expected_batches'][0],
                        batch_id='other-batch', expected_min_rows=moved, delivered_rows=moved))
                result = evaluate(data)
                self.assertIs(result['healthy'], False)
                item = incident_for(result, fault)
                self.assertIsNone(item['recommended_template_id'])
                self.assertIsNone(item['evidence']['batch_id'])
                self.assertTrue(item['evidence']['blocked_reason'].strip())
                conn = database(data)
                try:
                    run_monitoring_pass(conn, as_of=stamp())
                    rows = conn.execute(
                        'SELECT recommended_template_id, evidence_json FROM incidents '
                        'WHERE fault_type=? AND status=?', (fault, 'open')).fetchall()
                    self.assertEqual(len(rows), 1)
                    self.assertIsNone(rows[0]['recommended_template_id'])
                    evidence = json.loads(rows[0]['evidence_json'])
                    self.assertIsNone(evidence['batch_id'])
                    self.assertTrue(evidence['blocked_reason'].strip())
                finally:
                    conn.close()

    def test_negative_price_is_an_outlier(self):
        data = snapshot()
        set_revenue(data, -1)
        item = incident_for(evaluate(data), 'unusual_revenue')
        self.assertEqual(item['recommended_template_id'], 'quarantine_revenue_outliers')
        self.assertIn('ORD-000', json.dumps(item['evidence']))

    def test_future_batch_is_not_missing(self):
        data = broken('missing_batch')
        data['expected_batches'][-1].update(expected_by=stamp(30), source_status='pending')
        result = evaluate(data)
        self.assertNotIn('missing_batch', [i['fault_type'] for i in result['detected_incidents']])
        self.assert_check(result, 'missing_batch', 'pass')

    def test_statistical_checks_depend_on_history_not_only_price_limits(self):
        data = snapshot()
        set_revenue(data, 12500)
        anomalous = evaluate(data)
        self.assertIs(anomalous['healthy'], False)
        for kind in ('mad', 'z_score'):
            self.assert_check(anomalous, kind, 'fail')
        for run in data['historical_runs']:
            run['gross_revenue_cents'] += 10000
            run['avg_order_cents'] += 2500
        aligned = evaluate(data)
        for kind in ('mad', 'z_score'):
            self.assert_check(aligned, kind, 'pass')
        self.assertIs(aligned['healthy'], True)

    def test_constant_history_is_finite_and_healthy(self):
        data = snapshot()
        for run in data['historical_runs']:
            run.update(gross_revenue_cents=10000, avg_order_cents=2500)
        result = evaluate(data)
        self.assertIs(result['healthy'], True)
        json.dumps(result, allow_nan=False)
        for kind in ('mad', 'z_score'):
            self.assert_check(result, kind, 'pass')

    def test_freshness_sla_boundary_offset_and_explicit_time(self):
        for offset, shift, stale in ((0, 110, False), (0, 111, True),
                                     (240, 0, True), (0, 240, True), (60, 51, True)):
            with self.subTest(offset=offset, shift=shift):
                data = snapshot()
                data['meta']['clock_offset_minutes'] = offset
                result = evaluate(data, shift)
                self.assertIs(result['healthy'], not stale)
                self.assert_check(result, 'freshness', 'fail' if stale else 'pass')
                if stale:
                    self.assertEqual([i['fault_type'] for i in result['detected_incidents']], ['freshness'])
                    item = incident_for(result, 'freshness')
                    self.assertEqual(item['root_cause_node'], RAW)
                    self.assertFalse(item.get('recommended_template_id'))
                    self.assertTrue(item['evidence'])
                else:
                    self.assertEqual(result['detected_incidents'], [])

    def test_freshness_uses_latest_ingestion_and_timezone(self):
        data = snapshot()
        for row in data[RAW]:
            row['ingested_at'] = stamp(-300)
        data[RAW][1]['ingested_at'] = (NOW - timedelta(minutes=10)).astimezone(
            timezone(timedelta(hours=-5))).isoformat()
        result = evaluate(data)
        self.assert_check(result, 'freshness', 'pass')
        self.assertIs(result['healthy'], True)

    def test_offline_never_connects(self):
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('unexpected network')) as connect, \
             patch('socket.getaddrinfo', side_effect=AssertionError('unexpected DNS')) as dns:
            first = evaluate(broken('schema_drift'))
            second = evaluate(broken('schema_drift'))
        connect.assert_not_called()
        dns.assert_not_called()
        self.assertEqual(first['narrative']['mode'], 'offline_deterministic')
        self.assertTrue(first['narrative']['text'].strip())
        self.assertEqual(first['narrative'], second['narrative'])

    def test_unreachable_loopback_falls_back_without_losing_findings(self):
        data = broken('duplicate_ids')
        offline = evaluate(data)
        data['meta']['ollama_enabled'] = True
        start = time.monotonic()
        result = evaluate(data, ollama_endpoint='http://127.0.0.1:9/api/generate')
        self.assertLess(time.monotonic() - start, 2.0)
        narrative = result['narrative']
        self.assertEqual(narrative['mode'], 'degraded_fallback')
        self.assertTrue(narrative['degraded_reason'].strip())
        self.assertTrue(narrative['text'].strip())
        self.assertEqual(result['checks'], offline['checks'])
        self.assertEqual(result['detected_incidents'], offline['detected_incidents'])

    def test_recheck_preserves_receipt_only_for_same_revision_and_template(self):
        data = broken('schema_drift')
        conn = database(data)
        self.addCleanup(conn.close)
        run_monitoring_pass(conn, as_of=stamp())
        query = "SELECT * FROM incidents WHERE fault_type='schema_drift'"
        original = conn.execute(query).fetchone()
        identifier = original['incident_id']
        receipt = dict(incident_id=identifier, revision=data['revision'],
                       template_id=FAULTS['schema_drift'][1], valid_for_approval=True,
                       sql='UPDATE stg_orders_validated SET schema_valid=1 WHERE stg_id=1',
                       before={'invalid': 1}, after={'invalid': 0}, table_diffs={},
                       post_checks=[], blocked_reason='')
        save = 'UPDATE incidents SET dry_run_receipt_json=? WHERE incident_id=?'
        conn.execute(save, (json.dumps(receipt), identifier))
        conn.commit()
        run_monitoring_pass(conn, as_of=stamp(1))
        rows = conn.execute(query).fetchall()
        self.assertEqual(len(rows), 1)
        current = rows[0]
        self.assertEqual(current['incident_id'], identifier)
        self.assertEqual(current['status'], 'open')
        self.assertEqual(current['detection_revision'], data['revision'])
        self.assertEqual(json.loads(current['dry_run_receipt_json']), receipt)
        self.assertEqual(dict(conn.execute('SELECT * FROM metrics_counters'))['incidents_opened'], 1)
        conn.execute("UPDATE pipeline_meta SET value=? WHERE key='data_revision'",
                     (str(data['revision'] + 1),))
        conn.commit()
        run_monitoring_pass(conn, as_of=stamp(2))
        current = conn.execute(query).fetchone()
        self.assertEqual(current['incident_id'], identifier)
        self.assertEqual(current['detection_revision'], data['revision'] + 1)
        self.assertIsNone(current['dry_run_receipt_json'])
        receipt['revision'] += 1
        conn.execute(save, (json.dumps(receipt), identifier))
        conn.execute("UPDATE raw_orders_ingest SET legacy_price_usd=NULL WHERE order_id='ORD-000'")
        conn.commit()
        run_monitoring_pass(conn, as_of=stamp(3))
        current = conn.execute(query).fetchone()
        self.assertEqual(current['incident_id'], identifier)
        self.assertEqual(current['status'], 'open')
        self.assertIsNone(current['recommended_template_id'])
        self.assertIsNone(current['dry_run_receipt_json'])

    def test_quantity_requires_positive_integer_without_automatic_repair(self):
        for quantity in (0, -1, None, 1.5, '2', True, False):
            with self.subTest(quantity=quantity):
                data = snapshot()
                data[STAGE][2]['quantity'] = quantity
                result = evaluate(data)
                self.assertIs(result['healthy'], False)
                failed = [c for c in result['checks'] if c['status'] == 'fail']
                self.assertEqual([c['check_name'] for c in failed], ['quantity_positive'])
                self.assertEqual(failed[0]['target_node'], STAGE)
                self.assertEqual(int(failed[0]['observed_value']), 1)
                item = incident_for(result, 'invalid_quantity')
                self.assertEqual(item['root_cause_node'], STAGE)
                self.assertEqual(set(item['impacted_nodes']), DOWNSTREAM)
                self.assertIsNone(item['recommended_template_id'])
                self.assertEqual(item['evidence']['affected_count'], 1)
                self.assertEqual(item['evidence']['sample_rows'], [data[STAGE][2]])
        valid = snapshot()
        valid[STAGE][2]['quantity'] = 2
        result = evaluate(valid)
        self.assertTrue(result['healthy'])
        self.assertEqual([c['status'] for c in result['checks']
                          if c['check_name'] == 'quantity_positive'], ['pass'])
        data = snapshot()
        data[STAGE][0]['quantity'] = 0
        data[STAGE][1]['quantity'] = -3
        conn = database(data)
        self.addCleanup(conn.close)
        run_monitoring_pass(conn, as_of=stamp())
        check = conn.execute("SELECT status, observed_value FROM check_results WHERE check_name='quantity_positive'").fetchone()
        self.assertEqual(tuple(check), ('fail', '2'))
        row = conn.execute("SELECT * FROM incidents WHERE fault_type='invalid_quantity'").fetchone()
        self.assertEqual(row['status'], 'open')
        self.assertIsNone(row['recommended_template_id'])
        evidence = json.loads(row['evidence_json'])
        self.assertEqual({r['order_id'] for r in evidence['sample_rows']}, {'ORD-000', 'ORD-001'})

    def test_enabled_ollama_refuses_non_loopback_before_dns_or_connection(self):
        data = broken('schema_drift')
        offline = evaluate(data)
        data['meta']['ollama_enabled'] = True
        endpoints = ('http://192.0.2.1:11434/api/generate',
                     'http://example.invalid/api/generate',
                     'http://127.0.0.1.example.invalid/api/generate',
                     'http://127.0.0.1@192.0.2.1/api/generate',
                     'http://[2001:db8::1]:11434/api/generate')
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('unexpected network')) as connect, \
             patch('socket.getaddrinfo', side_effect=AssertionError('unexpected DNS')) as dns:
            for endpoint in endpoints:
                with self.subTest(endpoint=endpoint):
                    result = evaluate(data, ollama_endpoint=endpoint)
                    self.assertEqual(result['narrative']['mode'], 'degraded_fallback')
                    self.assertTrue(result['narrative']['degraded_reason'].strip())
                    self.assertEqual(result['narrative']['text'], offline['narrative']['text'])
                    self.assertEqual(result['detected_incidents'], offline['detected_incidents'])
                    self.assertEqual(result['checks'], offline['checks'])
        connect.assert_not_called()
        dns.assert_not_called()

    def test_slow_trickle_response_obeys_total_ollama_deadline(self):
        received = threading.Event()
        stop = threading.Event()
        sent = []

        class SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != '/api/generate':
                    self.send_error(404)
                    return
                self.rfile.read(int(self.headers['Content-Length']))
                received.set()
                body = b'{"response":"late narrative"}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        sent.append(byte)
                        if stop.wait(0.12):
                            break
                except OSError:
                    pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), SlowHandler)
        worker = threading.Thread(target=server.serve_forever,
                                  kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        try:
            data = broken('duplicate_ids')
            offline = evaluate(data)
            data['meta']['ollama_enabled'] = True
            endpoint = 'http://127.0.0.1:%d/api/generate' % server.server_port
            started = time.monotonic()
            result = evaluate(data, ollama_endpoint=endpoint)
            elapsed = time.monotonic() - started
            self.assertTrue(received.is_set())
            self.assertGreaterEqual(len(sent), 3)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(result['narrative']['mode'], 'degraded_fallback')
            self.assertRegex(result['narrative']['degraded_reason'].lower(), r'timed out|timeout|deadline')
            self.assertEqual(result['narrative']['text'], offline['narrative']['text'])
            self.assertEqual(result['checks'], offline['checks'])
            self.assertEqual(result['detected_incidents'], offline['detected_incidents'])
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            worker.join(timeout=1)

    def test_monitoring_pass_persists_findings_checks_and_metrics(self):
        for fault in (*FAULTS, 'freshness', None):
            with self.subTest(fault=fault):
                data = broken(fault) if fault in FAULTS else snapshot()
                if fault == 'freshness':
                    data['meta']['clock_offset_minutes'] = 240
                conn = database(data)
                try:
                    before = [tuple(row) for row in conn.execute('SELECT * FROM stg_orders_validated ORDER BY stg_id')]
                    run_monitoring_pass(conn, as_of=stamp())
                    checks = [dict(row) for row in conn.execute('SELECT * FROM check_results')]
                    self.assertTrue(checks)
                    self.assertTrue(all(c['status'] in ('pass', 'fail') for c in checks))
                    rows = [dict(row) for row in conn.execute('SELECT * FROM incidents')]
                    if fault is None:
                        self.assertEqual(rows, [])
                        self.assertTrue(all(c['status'] == 'pass' for c in checks))
                    else:
                        self.assert_check({'checks': checks}, fault, 'fail')
                        matches = [row for row in rows if row['fault_type'] == fault]
                        self.assertEqual(len(matches), 1)
                        row = matches[0]
                        root, template = FAULTS.get(fault, (RAW, None))
                        self.assertEqual(row['root_cause_node'], root)
                        self.assertEqual(row['recommended_template_id'] or None, template)
                        self.assertTrue(DOWNSTREAM.issubset(json.loads(row['impacted_nodes_json'])))
                        self.assertTrue(json.loads(row['evidence_json']))
                        self.assertIsInstance(json.loads(row['ml_diagnosis_json']), dict)
                        self.assertIsNone(row['resolved_revision'])
                        self.assertTrue(row['incident_id'])
                    metrics = dict(conn.execute('SELECT metric_key, metric_value FROM metrics_counters'))
                    self.assertEqual(metrics['monitoring_runs'], 1)
                    self.assertEqual(metrics['incidents_opened'], len(rows))
                    self.assertGreater(conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()[0], 0)
                    after = [tuple(row) for row in conn.execute('SELECT * FROM stg_orders_validated ORDER BY stg_id')]
                    self.assertEqual(before, after)
                finally:
                    conn.close()


class DiagnosisTests(unittest.TestCase):
    def test_diagnosis_exposes_training_neighbors_and_standardized_contributions(self):
        self.assertTrue(FEATURE_NAMES)
        self.assertEqual(len(FEATURE_NAMES), len(set(FEATURE_NAMES)))
        features = {key: 0.0 for key in FEATURE_NAMES}
        result = diagnose_features(features)
        self.assertEqual(result, diagnose_features(features))
        self.assertIn(result['predicted_class'], {'healthy', 'freshness'} | set(FAULTS))
        self.assertGreaterEqual(result['confidence'], 0)
        self.assertLessEqual(result['confidence'], 1)
        self.assertTrue(result['limitations'])
        neighbors = result['nearest_neighbors']
        self.assertTrue(neighbors)
        distances = [n['distance'] for n in neighbors]
        self.assertTrue(all(math.isfinite(d) and d >= 0 for d in distances))
        self.assertEqual(distances, sorted(distances))
        self.assertIn(result['predicted_class'], [n['label'] for n in neighbors])
        self.assertTrue(all(n['id'] is not None for n in neighbors))
        contributions = result['feature_contributions']
        self.assertIsInstance(contributions, dict)
        self.assertTrue(contributions)
        self.assertTrue(set(contributions).issubset(FEATURE_NAMES))
        self.assertTrue(all(math.isfinite(v) for v in contributions.values()))
        changed = diagnose_features({key: 100.0 for key in FEATURE_NAMES})
        self.assertNotEqual(changed['feature_contributions'], contributions)
        self.assertNotEqual(changed['nearest_neighbors'], neighbors)

    def test_heldout_benchmark_reproducibility_quality_and_nonleakage(self):
        result = run_heldout_benchmark(seed=42)
        self.assertEqual(result, run_heldout_benchmark(seed=42))
        json.dumps(result, allow_nan=False)
        for metric in ('macro_f1', 'false_alarm_rate', 'false_repair_suggestion_rate'):
            self.assertGreaterEqual(result[metric], 0)
            self.assertLessEqual(result[metric], 1)
        self.assertGreaterEqual(result['macro_f1'], 0.80)
        self.assertTrue(result['limitations'])
        if 'train_ids' in result or 'test_ids' in result:
            train, test = result['train_ids'], result['test_ids']
            self.assertTrue(train)
            self.assertTrue(test)
            self.assertEqual(len(train), len(set(train)))
            self.assertEqual(len(test), len(set(test)))
            self.assertTrue(set(train).isdisjoint(test))
        else:
            self.assertEqual(result['overlap_count'], 0)
        per_class = result['per_class']
        self.assertTrue((set(FAULTS) | {'healthy'}).issubset(per_class))
        matrix = result['confusion_matrix']
        self.assertTrue(matrix)
        scores = []
        for label, metrics in per_class.items():
            for key in ('precision', 'recall', 'f1'):
                self.assertGreaterEqual(metrics[key], 0)
                self.assertLessEqual(metrics[key], 1)
            p, r = metrics['precision'], metrics['recall']
            expected = 2 * p * r / (p + r) if p + r else 0
            self.assertAlmostEqual(metrics['f1'], expected, delta=0.002)
            scores.append(metrics['f1'])
        self.assertAlmostEqual(result['macro_f1'], sum(scores) / len(scores), delta=0.002)
        if isinstance(matrix, dict) and all(isinstance(row, dict) for row in matrix.values()):
            self.assertEqual(set(matrix), set(per_class))
            total = 0
            for label, row in matrix.items():
                self.assertTrue(set(row).issubset(per_class))
                self.assertTrue(all(isinstance(n, int) and n >= 0 for n in row.values()))
                support = sum(row.values())
                self.assertGreater(support, 0)
                total += support
                tp = row.get(label, 0)
                predicted = sum(other.get(label, 0) for other in matrix.values())
                self.assertAlmostEqual(per_class[label]['recall'], tp / support, delta=0.002)
                self.assertAlmostEqual(per_class[label]['precision'], tp / predicted if predicted else 0, delta=0.002)
            if 'test_ids' in result:
                self.assertEqual(total, len(result['test_ids']))
            healthy = matrix['healthy']
            self.assertAlmostEqual(result['false_alarm_rate'],
                                   1 - healthy.get('healthy', 0) / sum(healthy.values()), delta=0.002)


if __name__ == '__main__':
    unittest.main()
