import json
import re
import sqlite3
import unittest
from contextlib import closing

from dataguard import remediation as repair
from dataguard.comparison import get_workflow_comparison


TEMPLATES = {
    'schema_drift': 'normalize_schema_drift_v2',
    'duplicate_ids': 'deduplicate_staging_orders',
    'unusual_revenue': 'quarantine_revenue_outliers',
    'missing_batch': 'quarantine_missing_source_batch',
}
REVISION = 7
NOW = '2026-01-02T12:00:00+00:00'
TABLES = ('raw_orders_ingest', 'expected_batches', 'stg_orders_validated',
          'quarantined_orders', 'mart_daily_revenue', 'mart_customer_ltv',
          'exec_finance_kpi', 'historical_runs')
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


class ObservedConnection(sqlite3.Connection):
    def backup(self, target, *args, **kwargs):
        result = super().backup(target, *args, **kwargs)
        self.backups.append((target.execute('PRAGMA database_list').fetchone()[2],
                             snapshot(target)))
        return result


def snapshot(conn):
    return {table: [tuple(row) for row in conn.execute(
        'SELECT * FROM ' + table + ' ORDER BY rowid')] for table in TABLES}


def scalar(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def counter(conn, name):
    return scalar(conn, 'SELECT metric_value FROM metrics_counters WHERE metric_key=?', (name,))


def revision(conn):
    return int(scalar(conn, "SELECT value FROM pipeline_meta WHERE key='data_revision'"))


def fixture(fault):
    conn = sqlite3.connect(':memory:', factory=ObservedConnection)
    conn.row_factory = sqlite3.Row
    conn.backups = []
    conn.executescript(DDL)
    conn.executemany('INSERT INTO pipeline_meta VALUES (?, ?)', [
        ('data_revision', str(REVISION)), ('clock_offset_minutes', '0'),
        ('ollama_enabled', '0')])
    conn.executemany('INSERT INTO metrics_counters VALUES (?, 0)', [(key,) for key in (
        'faults_injected', 'monitoring_runs', 'incidents_opened', 'incidents_resolved',
        'dry_runs_executed', 'false_repairs_blocked', 'stale_approvals_refused',
        'duplicate_approvals_refused', 'rejected_inputs', 'csv_rows_ingested')])
    rows = [('A', 'C1', 2, 1250, 1), ('B', 'C2', 1, 2000, 1)]
    if fault == 'schema_drift':
        rows.append(('D', 'C1', 3, None, 0))
    elif fault == 'duplicate_ids':
        rows.append(rows[0])
    elif fault == 'unusual_revenue':
        rows.extend([('X', 'C3', 1, 500001, 1), ('Y', 'C4', 1, -1, 1),
                     ('LIMIT', 'C2', 1, 500000, 1)])
    conn.execute('INSERT INTO expected_batches VALUES (?,?,?,?,?,?)',
                 ('B1', NOW, len(rows), len(rows), 'delivered', 'open'))
    if fault == 'missing_batch':
        conn.execute('INSERT INTO expected_batches VALUES (?,?,?,?,?,?)',
                     ('LOST', NOW, 3, 0, 'missing', 'open'))
    for order, customer, qty, price, valid in rows:
        conn.execute('''INSERT INTO raw_orders_ingest
            (batch_id,order_id,legacy_price_usd,legacy_currency_code,payload_json,schema_version,ingested_at)
            VALUES (?,?,?,?,?,?,?)''', ('B1', order, '19.99' if not valid else None,
            'USD' if not valid else None, '{}', 'v2' if not valid else 'v1', NOW))
        conn.execute('''INSERT INTO stg_orders_validated
            (batch_id,order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at,schema_valid)
            VALUES (?,?,?,?,?,?,?,?,?,?)''', ('B1', order, customer, 'SKU-' + order,
            qty, price, 'USD', 'completed', NOW, valid))
    conn.executescript('''
        INSERT INTO mart_daily_revenue
        SELECT date(created_at),count(*),count(DISTINCT order_id),sum(quantity*unit_price_cents),
               avg(quantity*unit_price_cents),'complete' FROM stg_orders_validated GROUP BY date(created_at);
        INSERT INTO mart_customer_ltv
        SELECT customer_id,count(*),sum(quantity*unit_price_cents),max(created_at)
        FROM stg_orders_validated GROUP BY customer_id;
        INSERT INTO exec_finance_kpi
        SELECT 'main',count(*),sum(quantity*unit_price_cents),avg(quantity*unit_price_cents),
               count(DISTINCT customer_id),'unhealthy',max(created_at) FROM stg_orders_validated;
    ''')
    root = 'raw_orders_ingest' if fault in ('schema_drift', 'missing_batch') else 'stg_orders_validated'
    evidence = {'batch_id': 'LOST' if fault == 'missing_batch' else 'B1',
                'order_ids': {'schema_drift': ['D'], 'duplicate_ids': ['A'],
                              'unusual_revenue': ['X', 'Y'], 'missing_batch': []}[fault]}
    conn.execute('INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                 ('I1', NOW, NOW, 'open', 'critical', fault, fault, root,
                  json.dumps(['mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi']),
                  REVISION, None, TEMPLATES[fault], json.dumps(evidence), '{}', None, None))
    conn.commit()
    return conn


def evaluate(conn):
    # Independent contract checks over actual candidate rows.
    queries = {
        'schema_drift': 'SELECT count(*) FROM stg_orders_validated WHERE schema_valid=0 OR unit_price_cents IS NULL',
        'duplicate_ids': 'SELECT count(*)-count(DISTINCT order_id) FROM stg_orders_validated',
        'unusual_revenue': 'SELECT count(*) FROM stg_orders_validated WHERE unit_price_cents>500000 OR unit_price_cents<0',
        'missing_batch': "SELECT count(*) FROM expected_batches WHERE delivered_rows=0 AND expected_min_rows>0 AND resolution_state='open'",
    }
    checks = []
    incidents = []
    for fault, query in queries.items():
        count = scalar(conn, query)
        root = 'raw_orders_ingest' if fault in ('missing_batch', 'schema_drift') else 'stg_orders_validated'
        checks.append({'check_name': fault, 'status': 'fail' if count else 'pass',
                       'observed_value': str(count), 'target_node': root,
                       'threshold_spec': '0', 'category': 'contract', 'details': fault})
        if count:
            incidents.append({'fault_type': fault, 'root_cause_node': root,
                              'impacted_nodes': ['exec_finance_kpi'], 'evidence': {'count': count},
                              'ml_diagnosis': {}, 'recommended_template_id': TEMPLATES[fault]})
    return {'healthy': not incidents, 'checks': checks, 'detected_incidents': incidents,
            'evaluated_at': NOW}


def dry(conn, template, validator=evaluate):
    return repair.dry_run_remediation(conn, 'I1', template, validator_fn=validator)


def apply(conn, template, rev=REVISION, validator=evaluate):
    return repair.apply_remediation(conn, 'I1', template, rev, validator_fn=validator)


class RemediationTests(unittest.TestCase):
    def conflict(self, action, code):
        with self.assertRaises(repair.RemediationConflictError) as caught:
            action()
        error = caught.exception
        self.assertEqual(error.status, 409)
        self.assertIn(code, str(getattr(error, 'code', '')) + ' ' + str(error))

    def test_exact_whitelist_and_request_validation(self):
        self.assertEqual(set(repair.ALLOWED_TEMPLATES), set(TEMPLATES.values()))
        with closing(fixture('schema_drift')) as conn:
            for template in TEMPLATES.values():
                payload = {'template_id': template}
                self.assertEqual(repair.validate_template_request(payload), template)
                self.assertEqual(repair.validate_template_request(payload, conn=conn), template)
            self.assertEqual(counter(conn, 'rejected_inputs'), 0)
            valid = TEMPLATES['schema_drift']
            forbidden = [{'template_id': valid, key: value}
                         for key in ('sql', 'raw_sql', 'query') for value in ('DELETE FROM incidents', None)]
            invalid = [{'template_id': value} for value in ('unknown', '', None, [], {}, valid + ';')]
            for payload in forbidden + invalid + [{}]:
                with self.subTest(payload=payload):
                    before = counter(conn, 'rejected_inputs')
                    with self.assertRaises(repair.RemediationError) as caught:
                        repair.validate_template_request(payload, conn=conn)
                    self.assertEqual(caught.exception.status, 400)
                    self.assertEqual(counter(conn, 'rejected_inputs'), before + 1)
            original = snapshot(conn)
            for value in forbidden + invalid + [{'template_id': valid}, 'unknown', None, [], 42]:
                for operation in (dry, apply):
                    with self.subTest(operation=operation.__name__, value=value):
                        before = counter(conn, 'rejected_inputs')
                        with self.assertRaises(repair.RemediationError) as caught:
                            operation(conn, value)
                        self.assertEqual(caught.exception.status, 400)
                        self.assertEqual(counter(conn, 'rejected_inputs'), before + 1)
                        self.assertEqual(snapshot(conn), original)
                        self.assertEqual(revision(conn), REVISION)
            self.assertEqual(scalar(conn, 'SELECT count(*) FROM incidents'), 1)

    def assert_repaired(self, conn, fault):
        self.assertTrue(evaluate(conn)['healthy'])
        orders = [tuple(row) for row in conn.execute('''SELECT order_id,customer_id,quantity,
            unit_price_cents,schema_valid FROM stg_orders_validated ORDER BY order_id''')]
        expected = [('A', 'C1', 2, 1250, 1), ('B', 'C2', 1, 2000, 1)]
        if fault == 'schema_drift':
            expected.append(('D', 'C1', 3, 1999, 1))
        if fault == 'unusual_revenue':
            expected.append(('LIMIT', 'C2', 1, 500000, 1))
            quarantined = list(conn.execute('SELECT order_id,reason,row_snapshot_json FROM quarantined_orders ORDER BY order_id'))
            self.assertEqual([row[0] for row in quarantined], ['X', 'Y'])
            for order, reason, data in quarantined:
                self.assertTrue(reason)
                self.assertEqual(json.loads(data)['order_id'], order)
        self.assertEqual(orders, expected)
        total = sum(row[2] * row[3] for row in expected)
        kpis = list(conn.execute('SELECT total_orders,total_gmv_cents,active_customers,avg_order_value_cents FROM exec_finance_kpi'))
        self.assertEqual(len(kpis), 1)
        self.assertEqual(tuple(kpis[0][:3]), (len(expected), total, 2))
        self.assertAlmostEqual(kpis[0][3], total / len(expected), delta=0.01)
        daily = list(conn.execute('SELECT order_count,distinct_orders,gross_revenue_cents,completeness_status FROM mart_daily_revenue'))
        self.assertEqual(len(daily), 1)
        self.assertEqual(tuple(daily[0][:3]), (len(expected), len(expected), total))
        customers = [tuple(row) for row in conn.execute('SELECT customer_id,order_count,lifetime_value_cents FROM mart_customer_ltv ORDER BY customer_id')]
        self.assertEqual(customers, [(customer, sum(row[1] == customer for row in expected),
                                      sum(row[2] * row[3] for row in expected if row[1] == customer))
                                     for customer in ('C1', 'C2')])
        if fault == 'missing_batch':
            self.assertEqual(scalar(conn, "SELECT resolution_state FROM expected_batches WHERE batch_id='LOST'"), 'quarantined_missing_source')
            self.assertEqual(scalar(conn, "SELECT delivered_rows FROM expected_batches WHERE batch_id='LOST'"), 0)
            self.assertRegex(daily[0][3].lower(), 'incomplete|missing|partial')
            self.assertEqual(scalar(conn, "SELECT resolution_state FROM expected_batches WHERE batch_id='B1'"), 'open')

    def test_all_repairs_real_sandbox_receipts_and_transactional_apply(self):
        for fault, template in TEMPLATES.items():
            with self.subTest(fault=fault), closing(fixture(fault)) as conn:
                original = snapshot(conn)
                original_kpi = dict(conn.execute('SELECT * FROM exec_finance_kpi').fetchone())
                self.assertFalse(evaluate(conn)['healthy'])
                candidates = []

                def inspect(candidate):
                    result = evaluate(candidate)
                    if result['healthy']:
                        self.assertIsNot(candidate, conn)
                        self.assertEqual(scalar(candidate, 'SELECT file FROM pragma_database_list WHERE name=\'main\''), '')
                        self.assert_repaired(candidate, fault)
                        candidates.append(snapshot(candidate))
                    return result

                receipt = dry(conn, template, inspect)
                self.assertIn(('', original), conn.backups)
                self.assertTrue(candidates)
                self.assertEqual(snapshot(conn), original)
                self.assertEqual(revision(conn), REVISION)
                self.assertEqual(counter(conn, 'dry_runs_executed'), 1)
                self.assertEqual(counter(conn, 'false_repairs_blocked'), 0)
                self.assertIsNone(scalar(conn, 'SELECT resolved_revision FROM incidents'))
                self.assertEqual(receipt['incident_id'], 'I1')
                self.assertEqual(receipt['template_id'], template)
                self.assertEqual(receipt['revision'], REVISION)
                self.assertIs(receipt['valid_for_approval'], True)
                self.assertFalse(receipt['blocked_reason'])
                self.assertTrue(receipt['post_checks'])
                sql = receipt['sql']
                self.assertIsInstance(sql, str)
                self.assertRegex(sql, r'(?i)\b(update|delete|insert|replace)\b')
                for table in ('mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi'):
                    self.assertIn(table, sql.lower())
                target = 'expected_batches' if fault == 'missing_batch' else 'stg_orders_validated'
                self.assertIn(target, sql.lower())
                before = receipt['before']['exec_finance_kpi']
                after = receipt['after']['exec_finance_kpi']
                for key in ('total_orders', 'total_gmv_cents'):
                    self.assertEqual(before[key], original_kpi[key])
                self.assertEqual(after['total_orders'], len(candidates[-1]['stg_orders_validated']))
                self.assertEqual(after['total_gmv_cents'], {'schema_drift': 10497, 'duplicate_ids': 4500,
                                 'missing_batch': 4500, 'unusual_revenue': 504500}[fault])
                for table in ('stg_orders_validated', 'quarantined_orders', 'mart_daily_revenue',
                              'mart_customer_ltv', 'exec_finance_kpi', 'expected_batches'):
                    diff = receipt['table_diffs'][table]
                    self.assertEqual(diff['before'], len(original[table]))
                    self.assertEqual(diff['after'], len(candidates[-1][table]))
                stored = json.loads(scalar(conn, 'SELECT dry_run_receipt_json FROM incidents'))
                self.assertEqual(stored['revision'], REVISION)
                self.assertEqual(stored['template_id'], template)
                self.assertIs(stored['valid_for_approval'], True)
                trace = []
                conn.set_trace_callback(trace.append)
                apply(conn, template)
                conn.set_trace_callback(None)
                statements = [statement.strip().upper() for statement in trace]
                starts = [i for i, statement in enumerate(statements) if re.match(r'BEGIN\s+IMMEDIATE\b', statement)]
                self.assertTrue(starts, statements)
                mutations = [i for i, statement in enumerate(statements) if re.search(
                    r'\b(UPDATE|DELETE FROM|INSERT INTO|REPLACE INTO)\s+(STG_ORDERS_VALIDATED|EXPECTED_BATCHES|QUARANTINED_ORDERS|MART_DAILY_REVENUE|MART_CUSTOMER_LTV|EXEC_FINANCE_KPI)\b', statement)]
                self.assertTrue(mutations, statements)
                self.assertLess(starts[0], mutations[0])
                self.assertFalse(any(statement.startswith(('COMMIT', 'ROLLBACK')) for statement in statements[starts[0]:mutations[-1]]))
                self.assertFalse(conn.in_transaction)
                self.assert_repaired(conn, fault)
                self.assertEqual(snapshot(conn)['raw_orders_ingest'], original['raw_orders_ingest'])
                if fault == 'missing_batch':
                    self.assertEqual(snapshot(conn)['stg_orders_validated'], original['stg_orders_validated'])
                    self.assertFalse(any(re.search(r'\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+STG_ORDERS_VALIDATED\b', s) for s in statements))
                self.assertGreater(revision(conn), REVISION)
                self.assertEqual(scalar(conn, 'SELECT resolved_revision FROM incidents'), revision(conn))
                self.assertEqual(scalar(conn, 'SELECT status FROM incidents'), 'resolved')
                self.assertEqual(counter(conn, 'incidents_resolved'), 1)
                repaired = snapshot(conn)
                current = revision(conn)
                self.conflict(lambda: apply(conn, template), 'DUPLICATE_APPROVAL')
                self.assertEqual(counter(conn, 'duplicate_approvals_refused'), 1)
                self.assertEqual(counter(conn, 'stale_approvals_refused'), 0)
                self.assertEqual(counter(conn, 'incidents_resolved'), 1)
                self.assertEqual(snapshot(conn), repaired)
                self.assertEqual(revision(conn), current)

    def test_mismatched_repair_is_measured_and_cannot_be_approved(self):
        with closing(fixture('schema_drift')) as conn:
            original = snapshot(conn)
            wrong = TEMPLATES['duplicate_ids']
            receipt = dry(conn, wrong)
            self.assertIs(receipt['valid_for_approval'], False)
            self.assertTrue(receipt['blocked_reason'])
            self.assertTrue(receipt['post_checks'])
            self.assertEqual(counter(conn, 'false_repairs_blocked'), 1)
            self.conflict(lambda: apply(conn, wrong), 'UNVALIDATED_REPAIR')
            self.assertEqual(snapshot(conn), original)
            self.assertEqual(revision(conn), REVISION)
            self.assertIsNone(scalar(conn, 'SELECT resolved_revision FROM incidents'))

    def test_receipt_must_match_template_and_revision(self):
        with closing(fixture('schema_drift')) as conn:
            template = TEMPLATES['schema_drift']
            original = snapshot(conn)
            self.conflict(lambda: apply(conn, template), 'UNVALIDATED_REPAIR')
            self.assertTrue(dry(conn, template)['valid_for_approval'])
            self.conflict(lambda: apply(conn, TEMPLATES['duplicate_ids']), 'UNVALIDATED_REPAIR')
            conn.execute("UPDATE pipeline_meta SET value='8' WHERE key='data_revision'")
            conn.commit()
            self.conflict(lambda: apply(conn, template), 'STALE_REVISION')
            self.assertEqual(counter(conn, 'stale_approvals_refused'), 1)
            self.assertEqual(counter(conn, 'duplicate_approvals_refused'), 0)
            self.conflict(lambda: apply(conn, template, 8), 'UNVALIDATED_REPAIR')
            self.assertEqual(snapshot(conn), original)
            self.assertEqual(revision(conn), 8)
            self.assertIsNone(scalar(conn, 'SELECT resolved_revision FROM incidents'))

    def test_new_violation_blocks_otherwise_successful_repair(self):
        with closing(fixture('schema_drift')) as conn:
            original = snapshot(conn)
            conn.executescript('''CREATE TRIGGER introduce_duplicate AFTER UPDATE OF unit_price_cents
                ON stg_orders_validated WHEN NEW.order_id='D' AND NEW.unit_price_cents IS NOT NULL
                BEGIN
                    INSERT INTO stg_orders_validated(batch_id,order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at,schema_valid)
                    SELECT batch_id,order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at,schema_valid
                    FROM stg_orders_validated WHERE order_id='A' LIMIT 1;
                END;''')
            template = TEMPLATES['schema_drift']
            receipt = dry(conn, template)
            self.assertIs(receipt['valid_for_approval'], False)
            self.assertTrue(receipt['blocked_reason'])
            self.assertEqual(counter(conn, 'false_repairs_blocked'), 1)
            self.conflict(lambda: apply(conn, template), 'UNVALIDATED_REPAIR')
            self.assertEqual(snapshot(conn), original)

    def drift_with_unrelated_incident(self):
        conn = fixture('schema_drift')
        self.addCleanup(conn.close)
        conn.executescript('''
            INSERT INTO expected_batches VALUES
                ('PRIOR','2026-01-01T12:00:00+00:00',1,1,'delivered','open');
            INSERT INTO raw_orders_ingest
                (batch_id,order_id,payload_json,schema_version,ingested_at)
                VALUES ('PRIOR','P','{}','v1','2026-01-01T12:00:00+00:00');
            INSERT INTO stg_orders_validated
                (batch_id,order_id,customer_id,sku,quantity,unit_price_cents,
                 currency,status,created_at,schema_valid)
                VALUES ('PRIOR','P','C3','SKU-P',2,750,'USD','completed',
                        '2026-01-01T12:00:00+00:00',1);
            INSERT INTO mart_daily_revenue VALUES
                ('2026-01-01',1,1,1500,1500,'complete');
            UPDATE mart_daily_revenue SET completeness_status='incomplete'
                WHERE day='2026-01-02';
            INSERT INTO mart_customer_ltv VALUES
                ('C3',1,1500,'2026-01-01T12:00:00+00:00');
            UPDATE exec_finance_kpi SET total_orders=4,total_gmv_cents=6000,
                avg_order_value_cents=2000,active_customers=3,health_flag='incomplete';
        ''')
        conn.execute('INSERT INTO expected_batches VALUES (?,?,?,?,?,?)',
                     ('LOST', NOW, 3, 0, 'missing', 'open'))
        conn.execute('INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     ('I2', NOW, NOW, 'open', 'critical', 'missing_batch',
                      'Missing delivery', 'raw_orders_ingest',
                      json.dumps(['mart_daily_revenue', 'exec_finance_kpi']),
                      REVISION, None, TEMPLATES['missing_batch'],
                      json.dumps({'batch_id': 'LOST', 'order_ids': []}),
                      '{}', None, None))
        conn.commit()
        return conn

    def price_validator(self, expected_cents, observations):
        def validate(candidate):
            result = evaluate(candidate)
            count = scalar(candidate, '''SELECT count(*) FROM stg_orders_validated
                WHERE batch_id='B1' AND order_id='D'
                  AND (unit_price_cents IS NULL OR unit_price_cents != ?)''',
                           (expected_cents,))
            result['checks'].append({
                'check_name': 'staging_price_matches_contract',
                'target_node': 'stg_orders_validated',
                'category': 'contract', 'threshold_spec': '0',
                'observed_value': str(count),
                'status': 'fail' if count else 'pass',
            })
            result['healthy'] = result['healthy'] and not count
            observations.append((
                {item['fault_type'] for item in result['detected_incidents']},
                {check['check_name']: check['status'] for check in result['checks']},
                scalar(candidate, "SELECT unit_price_cents FROM stg_orders_validated WHERE order_id='D'"),
            ))
            return result
        return validate

    def assert_residual_price_failure(self, observations):
        self.assertGreaterEqual(len(observations), 2)
        baseline, repaired = observations[0], observations[-1]
        self.assertEqual(baseline[0], {'schema_drift', 'missing_batch'})
        self.assertEqual(repaired[0], {'missing_batch'})
        self.assertIsNone(baseline[2])
        self.assertEqual(repaired[2], 1999)
        self.assertEqual(baseline[1]['schema_drift'], 'fail')
        self.assertEqual(repaired[1]['schema_drift'], 'pass')
        for _, checks, _ in (baseline, repaired):
            self.assertEqual(checks['missing_batch'], 'fail')
            self.assertEqual(checks['staging_price_matches_contract'], 'fail')

    def test_schema_repair_preserves_unrelated_missing_delivery(self):
        conn = self.drift_with_unrelated_incident()
        original = snapshot(conn)
        template = TEMPLATES['schema_drift']
        expected_days = {
            '2026-01-01': ('complete', 1, 1500),
            '2026-01-02': ('incomplete', 3, 10497),
        }
        sandbox_results = []

        def assert_marts(days, kpi):
            self.assertEqual({row['day']: (row['completeness_status'],
                              row['order_count'], row['gross_revenue_cents'])
                              for row in days}, expected_days)
            self.assertEqual(kpi['health_flag'], 'incomplete')
            self.assertEqual(kpi['total_orders'], 4)
            self.assertEqual(kpi['total_gmv_cents'], 11997)

        def assert_preserved(candidate):
            state = snapshot(candidate)
            for table in ('raw_orders_ingest', 'expected_batches', 'quarantined_orders'):
                self.assertEqual(state[table], original[table], table)
            self.assertEqual(tuple(candidate.execute('''SELECT status,resolved_revision
                FROM incidents WHERE incident_id='I2' AND fault_type='missing_batch'
                ''').fetchone()), ('open', None))
            self.assertEqual(tuple(candidate.execute('''SELECT unit_price_cents,schema_valid
                FROM stg_orders_validated WHERE order_id='D' ''').fetchone()), (1999, 1))
            self.assertEqual(scalar(candidate, 'SELECT count(*) FROM stg_orders_validated'), 4)
            assert_marts(candidate.execute('SELECT * FROM mart_daily_revenue'),
                         candidate.execute('SELECT * FROM exec_finance_kpi').fetchone())
            self.assertEqual([item['fault_type'] for item in evaluate(candidate)['detected_incidents']],
                             ['missing_batch'])

        def inspect(candidate):
            result = evaluate(candidate)
            if not any(item['fault_type'] == 'schema_drift'
                       for item in result['detected_incidents']):
                self.assertIsNot(candidate, conn)
                assert_preserved(candidate)
                sandbox_results.append(True)
            return result

        self.assertEqual({item['fault_type'] for item in evaluate(conn)['detected_incidents']},
                         {'schema_drift', 'missing_batch'})
        receipt = dry(conn, template, inspect)
        self.assertTrue(sandbox_results)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        self.assertEqual(snapshot(conn), original)
        self.assertEqual(revision(conn), REVISION)
        self.assertEqual(scalar(conn, "SELECT count(*) FROM incidents WHERE status='open'"), 2)
        assert_marts(receipt['after']['mart_daily_revenue'], receipt['after']['exec_finance_kpi'])
        checks = {check['check_name']: check['status'] for check in receipt['post_checks']}
        self.assertEqual(checks['schema_drift'], 'pass')
        self.assertEqual(checks['missing_batch'], 'fail')

        result = apply(conn, template, receipt['revision'])
        self.assertFalse(conn.in_transaction)
        self.assertEqual(result['status'], 'resolved')
        self.assertGreater(revision(conn), REVISION)
        self.assertEqual(tuple(conn.execute('''SELECT status,resolved_revision
            FROM incidents WHERE incident_id='I1' ''').fetchone()), ('resolved', revision(conn)))
        assert_preserved(conn)
        self.assertEqual(counter(conn, 'incidents_resolved'), 1)
        self.assertEqual(counter(conn, 'false_repairs_blocked'), 0)

    def test_residual_staging_price_failure_blocks_sandbox(self):
        conn = self.drift_with_unrelated_incident()
        original = snapshot(conn)
        blocked = counter(conn, 'false_repairs_blocked')
        observations = []
        template = TEMPLATES['schema_drift']
        receipt = dry(conn, template, self.price_validator(2000, observations))
        self.assert_residual_price_failure(observations)
        self.assertIs(receipt['valid_for_approval'], False)
        self.assertTrue(receipt['blocked_reason'])
        checks = {check['check_name']: check['status'] for check in receipt['post_checks']}
        self.assertEqual(checks['schema_drift'], 'pass')
        self.assertEqual(checks['staging_price_matches_contract'], 'fail')
        self.assertEqual(checks['missing_batch'], 'fail')
        stored = json.loads(scalar(conn, "SELECT dry_run_receipt_json FROM incidents WHERE incident_id='I1'"))
        self.assertIs(stored['valid_for_approval'], False)
        self.assertEqual(counter(conn, 'false_repairs_blocked'), blocked + 1)
        self.conflict(lambda: apply(conn, template), 'UNVALIDATED_REPAIR')
        self.assertEqual(counter(conn, 'false_repairs_blocked'), blocked + 1)
        self.assertEqual(snapshot(conn), original)
        self.assertEqual(revision(conn), REVISION)
        self.assertEqual(scalar(conn, "SELECT count(*) FROM incidents WHERE status='open'"), 2)
        self.assertEqual(counter(conn, 'incidents_resolved'), 0)

    def test_residual_staging_price_failure_rolls_back_live_approval(self):
        conn = self.drift_with_unrelated_incident()
        template = TEMPLATES['schema_drift']
        sandbox = []
        receipt = dry(conn, template, self.price_validator(1999, sandbox))
        self.assertIs(receipt['valid_for_approval'], True)
        self.assertEqual(sandbox[-1][0], {'missing_batch'})
        self.assertEqual(sandbox[-1][1]['schema_drift'], 'pass')
        self.assertEqual(sandbox[-1][1]['staging_price_matches_contract'], 'pass')
        self.assertEqual(sandbox[-1][1]['missing_batch'], 'fail')
        self.assertEqual(counter(conn, 'false_repairs_blocked'), 0)
        original = snapshot(conn)
        prior_revision = revision(conn)
        self.assertEqual(prior_revision, REVISION)

        def records(table):
            return [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]

        unchanged = {table: records(table) for table in (
            'incidents', 'audit_events', 'check_results', 'pipeline_meta')}
        metrics = dict(conn.execute('SELECT metric_key,metric_value FROM metrics_counters'))
        observations = []
        validator = self.price_validator(2000, observations)
        self.conflict(lambda: apply(conn, template, receipt['revision'], validator),
                      'POST_CHECK_FAILED')
        self.assert_residual_price_failure(observations)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(snapshot(conn), original)
        self.assertEqual(revision(conn), prior_revision)
        for table, rows in unchanged.items():
            self.assertEqual(records(table), rows, table)
        self.assertEqual(scalar(conn, "SELECT status FROM incidents WHERE incident_id='I1'"), 'open')
        self.assertIsNone(scalar(conn, "SELECT resolved_revision FROM incidents WHERE incident_id='I1'"))
        self.assertEqual(scalar(conn, "SELECT status FROM incidents WHERE incident_id='I2'"), 'open')
        metrics['false_repairs_blocked'] += 1
        self.assertEqual(dict(conn.execute('SELECT metric_key,metric_value FROM metrics_counters')), metrics)
        self.assertEqual(counter(conn, 'false_repairs_blocked'), 1)
        self.assertEqual(counter(conn, 'incidents_resolved'), 0)

    def test_failed_live_mart_write_rolls_back_every_repair_write(self):
        with closing(fixture('schema_drift')) as conn:
            template = TEMPLATES['schema_drift']
            self.assertTrue(dry(conn, template)['valid_for_approval'])
            original = snapshot(conn)
            for operation in ('INSERT', 'UPDATE', 'DELETE'):
                conn.execute('CREATE TRIGGER fail_' + operation + ' BEFORE ' + operation +
                             " ON exec_finance_kpi BEGIN SELECT RAISE(ABORT, 'mart unavailable'); END")
            conn.commit()
            with self.assertRaises((sqlite3.DatabaseError, repair.RemediationError)):
                apply(conn, template)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(snapshot(conn), original)
            self.assertEqual(revision(conn), REVISION)
            self.assertEqual(counter(conn, 'incidents_resolved'), 0)
            self.assertIsNone(scalar(conn, 'SELECT resolved_revision FROM incidents'))


class ComparisonTests(unittest.TestCase):
    def test_documented_schema_drift_workflow(self):
        comparison = get_workflow_comparison()
        self.assertIsInstance(comparison, dict)
        sources = json.dumps(comparison['sources']).lower()
        self.assertIn('https://docs.getmontecarlo.com/docs/troubleshooting-agent', sources)
        self.assertIn('https://docs.soda.io/', sources)
        disclaimer = comparison['disclaimer'].lower()
        self.assertRegex(disclaimer, r'\b(no|not|without|never|neither)\b')
        self.assertRegex(disclaimer, r'live|trial|hands.on|tested|access')
        rows = comparison['rows']
        self.assertIsInstance(rows, list)
        self.assertGreaterEqual(len(rows), 4)
        for row in rows:
            for key in ('step', 'monte_carlo', 'soda', 'dataguard'):
                self.assertIsInstance(row[key], str)
                self.assertTrue(row[key].strip())
        body = json.dumps(comparison, ensure_ascii=False).lower()
        workflow = json.dumps(rows, ensure_ascii=False).lower()
        self.assertRegex(body, r'schema[ _-]drift')
        for pattern in (r'detect|alert|monitor', r'investigat|lineage|root cause|diagnos',
                        r'sandbox|dry.run|validat', r'approv|review', r'replay|revisit|return|history'):
            self.assertRegex(workflow, pattern)
        self.assertIn('github', body)
        self.assertRegex(body, r'\bdiff|pull request')
        self.assertRegex(body, r'acceptance|\bgates?\b')
        self.assertRegex(body, r'trade[ _-]?offs?')
        self.assertRegex(body, r'\bgaps?\b|limitations?')
        self.assertRegex(body, r'\d+\s*(?:-|–|—|to)\s*\d+\s*(?:min|hour|day|week|h\b|m\b)')


if __name__ == '__main__':
    unittest.main()
