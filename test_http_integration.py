import concurrent.futures
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from dataguard.server import DataGuardServer


CSV_HEADER = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at\n'
TEMPLATES = {
    'schema_drift': 'normalize_schema_drift_v2',
    'duplicate_ids': 'deduplicate_staging_orders',
    'missing_batch': 'quarantine_missing_source_batch',
    'unusual_revenue': 'quarantine_revenue_outliers',
}
DATA_TABLES = (
    'raw_orders_ingest', 'expected_batches', 'stg_orders_validated',
    'quarantined_orders', 'mart_daily_revenue', 'mart_customer_ltv',
    'exec_finance_kpi',
)


def csv_row(order_id, price=2500):
    return f'{order_id},C-HTTP,SKU-HTTP,2,{price},USD,paid,2026-01-15T12:00:00+00:00\n'


def data(snapshot):
    return {key: snapshot[key] for key in DATA_TABLES}


class HTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = str(Path(directory.name) / 'integration.db')
        # Reserve a non-listening loopback port for real connection refusal.
        self.unavailable = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(self.unavailable.close)
        self.unavailable.bind(('127.0.0.1', 0))
        port = self.unavailable.getsockname()[1]
        self.endpoint = f'http://127.0.0.1:{port}/api/generate'
        self.server = None
        self.addCleanup(self.stop_server)
        self.start_server()

    def start_server(self):
        self.server = DataGuardServer(
            ('127.0.0.1', 0), self.db, ollama_endpoint=self.endpoint
        )
        host, port = self.server.server_address[:2]
        self.assertEqual(host, '127.0.0.1')
        self.assertGreater(port, 0)
        self.base = f'http://{host}:{port}'
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={'poll_interval': 0.02}, daemon=True,
        )
        self.thread.start()

    def stop_server(self):
        if self.server is not None:
            if hasattr(self, 'thread') and self.thread.is_alive():
                self.server.shutdown()
                self.thread.join(5)
                self.assertFalse(self.thread.is_alive())
            self.server.server_close()
            self.server = None

    def request(self, path, payload=None, *, headers=None, raw=None):
        body = raw
        if payload is not None:
            body = json.dumps(payload).encode('utf-8')
        fields = {}
        if body is not None:
            fields.update({'Origin': self.base, 'Content-Type': 'application/json'})
        fields.update(headers or {})
        req = urllib.request.Request(self.base + path, data=body, headers=fields)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(req, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    def api(self, path, payload=None, expected=200, **kwargs):
        status, headers, body = self.request('/api/' + path, payload, **kwargs)
        self.assertEqual(status, expected, (path, body[:1000]))
        self.assertEqual(headers.get_content_type(), 'application/json')
        result = json.loads(body)
        self.assertIsInstance(result, dict)
        return result

    def state(self):
        return self.api('state')

    def incident_path(self, incident):
        return 'incidents/' + urllib.parse.quote(incident['incident_id'], safe='')

    def break_pipeline(self, fault):
        before = self.state()
        self.api('pipeline/break', {'fault_type': fault})
        state = self.state()
        self.assertGreater(state['revision'], before['revision'])
        for metric in ('faults_injected', 'monitoring_runs', 'incidents_opened'):
            self.assertGreater(state['metrics'][metric], before['metrics'][metric])
        matches = [i for i in state['incidents']
                   if i['fault_type'] == fault and i['status'] != 'resolved']
        self.assertEqual(len(matches), 1)
        incident = matches[0]
        self.assertEqual(incident['recommended_template_id'], TEMPLATES[fault])
        expected_root = ('raw_orders_ingest' if fault in ('schema_drift', 'missing_batch')
                         else 'stg_orders_validated')
        self.assertEqual(incident['root_cause_node'], expected_root)
        self.assertIn('exec_finance_kpi', incident['impacted_nodes'])
        for key in ('evidence', 'ml_diagnosis'):
            self.assertIsInstance(incident[key], dict)
            self.assertTrue(incident[key])
        self.assertTrue(any(c['status'] == 'fail' and c['revision'] == state['revision']
                            for c in state['check_results']))
        detail = self.api(self.incident_path(incident))
        self.assertEqual(detail['incident_id'], incident['incident_id'])
        self.assertEqual(detail['evidence'], incident['evidence'])
        return incident, state

    def dry_run(self, incident, template=None):
        template = template or incident['recommended_template_id']
        return self.api(self.incident_path(incident) + '/dry-run', {'template_id': template})

    def apply(self, incident, receipt, expected=200):
        return self.api(self.incident_path(incident) + '/apply', {
            'template_id': receipt['template_id'], 'revision': receipt['revision'],
        }, expected)

    def conflict(self, result, code):
        self.assertIn(code, json.dumps(result))

    def test_assets_and_traversal(self):
        assets = {
            '/': ('text/html', b'btn-break-pipeline'),
            '/styles.css': ('text/css', b'focus-visible'),
            '/renderers.mjs': ('javascript', b'renderOrdersTable'),
            '/app.mjs': ('javascript', b'/api/'),
            '/favicon.ico': ('image/svg+xml', b'<svg'),
        }
        for path, (mime, marker) in assets.items():
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers.get_content_type())
                self.assertIn(marker, body)
                self.assertEqual(headers.get('X-Content-Type-Options'), 'nosniff')
                self.assertTrue(headers.get('Content-Security-Policy', '').strip())
                if path == '/favicon.ico':
                    self.assertEqual(headers.get_content_type(), 'image/svg+xml')
                    svg = ET.fromstring(body)
                    namespace = '{http://www.w3.org/2000/svg}'
                    self.assertEqual(svg.tag, namespace + 'svg')
                    self.assertEqual(svg.get('viewBox'), '0 0 40 44')
                    paths = svg.findall('.//' + namespace + 'path')
                    facets = {p.get('d') for p in paths if p.get('fill') not in (None, 'none')}
                    self.assertTrue({'M20 1 38 8 20 17 2 8Z',
                                     'M2 8 20 17 20 43 7 32 2 21Z',
                                     'M38 8 20 17 20 43 33 32 38 21Z'} <= facets)
                    self.assertTrue(any(p.get('stroke') and p.get('d') == 'm12 22 5 5 11-12'
                                        for p in paths))
        for path in ('/../dataguard/server.py', '/%2e%2e/dataguard/server.py',
                     '/%2e%2e%2fserver.py', '/dataguard/server.py'):
            with self.subTest(path=path):
                status, _, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertNotIn(b'class DataGuardServer', body)

    def test_fresh_state_and_read_endpoints(self):
        self.assertTrue(self.api('health'))
        state = self.state()
        self.assertEqual(state['revision'], 1)
        self.assertEqual(len(state['historical_runs']), 16)
        self.assertTrue(state['stg_orders_validated'])
        self.assertGreater(state['exec_finance_kpi']['total_gmv_cents'], 0)
        self.assertEqual(len(state['lineage']['nodes']), 5)
        self.assertTrue(state['lineage']['edges'])
        self.assertEqual(state['narrative']['mode'], 'offline_deterministic')
        for template in TEMPLATES.values():
            self.assertIn(template, json.dumps(state['templates']))
        benchmark = self.api('benchmark')
        self.assertGreaterEqual(benchmark['macro_f1'], 0.8)
        for key in ('macro_f1', 'false_alarm_rate', 'false_repair_suggestion_rate'):
            self.assertTrue(0 <= benchmark[key] <= 1)
        self.assertTrue(benchmark['confusion_matrix'])
        self.assertTrue(benchmark['limitations'])
        comparison = self.api('comparison')
        self.assertTrue(comparison['rows'])
        self.assertTrue(comparison['disclaimer'])
        self.assertTrue(comparison['sources'])
        self.assertEqual(self.state()['revision'], state['revision'])
        self.api('incidents/absent-http-incident', expected=404)

    def lifecycle(self, fault):
        initial = self.state()
        incident, broken = self.break_pipeline(fault)
        rows = broken['stg_orders_validated']
        if fault == 'schema_drift':
            self.assertTrue(any(r['schema_valid'] == 0 and r['unit_price_cents'] is None
                                for r in rows))
        elif fault == 'duplicate_ids':
            self.assertLess(len({r['order_id'] for r in rows}), len(rows))
        elif fault == 'unusual_revenue':
            self.assertTrue(any(r['unit_price_cents'] > 500000 or r['unit_price_cents'] < 0
                                for r in rows))
        else:
            missing = {b['batch_id'] for b in broken['expected_batches']
                       if b['delivered_rows'] == 0 and b['resolution_state'] == 'open'}
            self.assertTrue(missing)
        receipt = self.dry_run(incident)
        self.assertIs(receipt['valid_for_approval'], True, receipt)
        self.assertEqual(receipt['incident_id'], incident['incident_id'])
        self.assertEqual(receipt['template_id'], TEMPLATES[fault])
        self.assertEqual(receipt['revision'], broken['revision'])
        self.assertRegex(receipt['sql'].upper(), r'\b(UPDATE|DELETE|INSERT)\b')
        self.assertTrue(receipt['table_diffs'])
        self.assertTrue(receipt['post_checks'])
        self.assertEqual(receipt['before']['exec_finance_kpi']['total_gmv_cents'],
                         broken['exec_finance_kpi']['total_gmv_cents'])
        sandboxed = self.state()
        self.assertEqual(data(sandboxed), data(broken))
        self.assertEqual(sandboxed['revision'], broken['revision'])
        self.assertEqual(sandboxed['metrics']['dry_runs_executed'],
                         broken['metrics']['dry_runs_executed'] + 1)
        self.apply(incident, receipt)
        fixed = self.state()
        self.assertGreater(fixed['revision'], broken['revision'])
        self.assertGreater(fixed['metrics']['monitoring_runs'], sandboxed['metrics']['monitoring_runs'])
        self.assertEqual(fixed['metrics']['incidents_resolved'],
                         broken['metrics']['incidents_resolved'] + 1)
        detail = self.api(self.incident_path(incident))
        self.assertEqual(detail['status'], 'resolved')
        self.assertEqual(detail['resolved_revision'], fixed['revision'])
        self.assertEqual(detail['evidence'], incident['evidence'])
        self.assertTrue(detail['resolution_summary'])
        checks = [c for c in fixed['check_results'] if c['revision'] == fixed['revision']]
        self.assertTrue(checks)
        self.assertTrue(all(c['status'] == 'pass' for c in checks), checks)
        self.assertGreater(len(fixed['audit_events']), len(initial['audit_events']))
        for key in ('total_orders', 'total_gmv_cents'):
            self.assertEqual(fixed['exec_finance_kpi'][key], receipt['after']['exec_finance_kpi'][key])
        self.assertEqual(fixed['exec_finance_kpi']['total_gmv_cents'],
                         sum(r['gross_revenue_cents'] for r in fixed['mart_daily_revenue']))
        repaired = fixed['stg_orders_validated']
        if fault == 'schema_drift':
            self.assertEqual(len(repaired), len(rows))
            self.assertTrue(all(r['schema_valid'] == 1 and r['unit_price_cents'] is not None
                                for r in repaired))
        elif fault == 'duplicate_ids':
            self.assertEqual(len(repaired), len({r['order_id'] for r in rows}))
            self.assertEqual({r['order_id'] for r in repaired}, {r['order_id'] for r in rows})
        elif fault == 'unusual_revenue':
            outliers = {r['stg_id'] for r in rows
                        if r['unit_price_cents'] > 500000 or r['unit_price_cents'] < 0}
            self.assertTrue(outliers.isdisjoint(r['stg_id'] for r in repaired))
            self.assertTrue(outliers.issubset(r['stg_id'] for r in fixed['quarantined_orders']))
        else:
            for table in ('raw_orders_ingest', 'stg_orders_validated'):
                self.assertEqual(fixed[table], broken[table])
                self.assertFalse(any(r['batch_id'] in missing for r in fixed[table]))
            batches = {b['batch_id']: b for b in fixed['expected_batches']}
            for batch in missing:
                self.assertEqual(batches[batch]['resolution_state'], 'quarantined_missing_source')
                self.assertEqual(batches[batch]['delivered_rows'], 0)
            self.assertTrue(any('incomplete' in r['completeness_status'].lower()
                                for r in fixed['mart_daily_revenue']))
        return incident, receipt, fixed

    def test_schema_recovery_duplicate_refusal_and_restart(self):
        incident, receipt, fixed = self.lifecycle('schema_drift')
        self.conflict(self.apply(incident, receipt, 409), 'DUPLICATE_APPROVAL')
        after = self.state()
        self.assertEqual(data(after), data(fixed))
        self.assertEqual(after['revision'], fixed['revision'])
        self.assertEqual(after['metrics']['duplicate_approvals_refused'],
                         fixed['metrics']['duplicate_approvals_refused'] + 1)
        self.assertEqual(after['metrics']['incidents_resolved'], fixed['metrics']['incidents_resolved'])
        self.stop_server()
        self.start_server()
        restored = self.state()
        for key in ('incidents', 'metrics', 'revision', 'audit_events'):
            self.assertEqual(restored[key], after[key])
        self.assertEqual(data(restored), data(after))
        self.assertEqual(self.api(self.incident_path(incident))['status'], 'resolved')

    def test_duplicate_order_recovery(self):
        self.lifecycle('duplicate_ids')

    def test_missing_batch_never_fabricates_rows(self):
        self.lifecycle('missing_batch')

    def test_revenue_quarantine_recovery(self):
        self.lifecycle('unusual_revenue')

    def test_unvalidated_and_false_repair_refused(self):
        incident, broken = self.break_pipeline('schema_drift')
        request = {'template_id': TEMPLATES['schema_drift'], 'revision': broken['revision']}
        self.conflict(self.apply(incident, request, 409), 'UNVALIDATED_REPAIR')
        receipt = self.dry_run(incident, TEMPLATES['duplicate_ids'])
        self.assertIs(receipt['valid_for_approval'], False)
        self.assertTrue(receipt['blocked_reason'])
        self.assertTrue(receipt['post_checks'])
        self.conflict(self.apply(incident, receipt, 409), 'UNVALIDATED_REPAIR')
        after = self.state()
        self.assertEqual(after['metrics']['false_repairs_blocked'],
                         broken['metrics']['false_repairs_blocked'] + 1)
        self.assertEqual(after['revision'], broken['revision'])
        self.assertEqual(data(after), data(broken))
        self.assertNotEqual(self.api(self.incident_path(incident))['status'], 'resolved')

    def test_other_client_csv_invalidates_receipt(self):
        incident, broken = self.break_pipeline('duplicate_ids')
        receipt = self.dry_run(incident)
        self.assertIs(receipt['valid_for_approval'], True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(self.api, 'orders/csv', {
                'batch_id': 'HTTP-NEW', 'csv_text': CSV_HEADER + csv_row('HTTP-NEW-1'),
            })
            reader = pool.submit(self.state)
            writer.result(timeout=12)
            reader.result(timeout=12)
        changed = self.state()
        self.assertGreater(changed['revision'], receipt['revision'])
        self.assertEqual(changed['metrics']['csv_rows_ingested'], broken['metrics']['csv_rows_ingested'] + 1)
        self.assertTrue(any(r['order_id'] == 'HTTP-NEW-1' for r in changed['stg_orders_validated']))
        self.conflict(self.apply(incident, receipt, 409), 'STALE_REVISION')
        after = self.state()
        self.assertEqual(after['metrics']['stale_approvals_refused'],
                         changed['metrics']['stale_approvals_refused'] + 1)
        self.assertEqual(after['revision'], changed['revision'])
        self.assertEqual(data(after), data(changed))

    def test_simultaneous_approvals_commit_once(self):
        incident, broken = self.break_pipeline('schema_drift')
        receipt = self.dry_run(incident)
        self.assertIs(receipt['valid_for_approval'], True)
        barrier = threading.Barrier(2)

        def approve():
            barrier.wait(timeout=5)
            return self.request('/api/' + self.incident_path(incident) + '/apply', {
                'template_id': receipt['template_id'], 'revision': receipt['revision'],
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: approve(), range(2)))
        self.assertEqual(sorted(r[0] for r in results), [200, 409])
        self.conflict(json.loads(next(r[2] for r in results if r[0] == 409)), 'DUPLICATE_APPROVAL')
        state = self.state()
        self.assertEqual(state['metrics']['incidents_resolved'], broken['metrics']['incidents_resolved'] + 1)
        self.assertEqual(state['metrics']['duplicate_approvals_refused'],
                         broken['metrics']['duplicate_approvals_refused'] + 1)
        self.assertEqual(state['exec_finance_kpi']['total_gmv_cents'],
                         receipt['after']['exec_finance_kpi']['total_gmv_cents'])

    def test_reject_sql_and_unknown_templates(self):
        incident, before = self.break_pipeline('schema_drift')
        base = self.incident_path(incident)
        rejected = before['metrics']['rejected_inputs']
        for action in ('dry-run', 'apply'):
            for extra in ({'sql': 'DELETE FROM stg_orders_validated'},
                          {'raw_sql': 'SELECT 1'}, {'query': 'SELECT 1'},
                          {'template_id': 'untrusted-template'}):
                with self.subTest(action=action, extra=extra):
                    body = {'template_id': TEMPLATES['schema_drift']}
                    if action == 'apply':
                        body['revision'] = before['revision']
                    body.update(extra)
                    self.api(base + '/' + action, body, 400)
                    rejected += 1
                    state = self.state()
                    self.assertEqual(state['metrics']['rejected_inputs'], rejected)
                    self.assertEqual(state['revision'], before['revision'])
                    self.assertEqual(data(state), data(before))

    def test_csv_atomic_rejection_and_valid_import(self):
        before = self.state()
        invalid = CSV_HEADER + csv_row('HTTP-GOOD') + csv_row('HTTP-BAD', -1)
        result = self.api('orders/csv', {'csv_text': invalid}, 422)
        self.assertIsInstance(result['errors'], list)
        self.assertTrue(any(e['row'] == 3 and e['message'] for e in result['errors']))
        after = self.state()
        self.assertEqual(data(after), data(before))
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual(after['metrics']['csv_rows_ingested'], before['metrics']['csv_rows_ingested'])
        self.assertEqual(after['metrics']['rejected_inputs'], before['metrics']['rejected_inputs'] + 1)
        valid = CSV_HEADER + csv_row('HTTP-GOOD') + csv_row('HTTP-GOOD-2', 1500)
        self.api('orders/csv', {'csv_text': valid, 'batch_id': 'HTTP-IMPORT'})
        imported = self.state()
        self.assertGreater(imported['revision'], before['revision'])
        self.assertEqual(imported['metrics']['csv_rows_ingested'], before['metrics']['csv_rows_ingested'] + 2)
        for table in ('raw_orders_ingest', 'stg_orders_validated'):
            rows = [r for r in imported[table] if r['batch_id'] == 'HTTP-IMPORT']
            self.assertEqual(sorted(r['order_id'] for r in rows), ['HTTP-GOOD', 'HTTP-GOOD-2'])
        self.assertEqual(imported['exec_finance_kpi']['total_gmv_cents'],
                         before['exec_finance_kpi']['total_gmv_cents'] + 8000)

    def test_missing_origin_rejected_without_mutation(self):
        before = self.state()
        # Bypass request(), which supplies a valid Origin by default.
        request = urllib.request.Request(
            self.base + '/api/pipeline/break',
            data=json.dumps({'fault_type': 'schema_drift'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        self.assertFalse(request.has_header('Origin'))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            with opener.open(request, timeout=10) as response:
                response.read()
        with caught.exception as response:
            self.assertEqual(response.code, 403)
            self.assertEqual(response.headers.get_content_type(), 'application/json')
            self.assertEqual(json.load(response)['error']['code'], 'FORBIDDEN')
        self.assertFalse(request.has_header('Origin'))
        after = self.state()
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual(data(after), data(before))
        for key in ('historical_runs', 'incidents', 'check_results',
                    'audit_events', 'metrics', 'meta'):
            self.assertEqual(after[key], before[key], key)

    def test_origin_host_content_type_size_and_malformed_requests(self):
        before = self.state()
        path = '/api/pipeline/break'
        payload = {'fault_type': 'schema_drift'}
        for headers in ({'Origin': 'https://evil.example'},
                        {'Origin': self.base + '.evil.example'},
                        {'Host': 'evil.example', 'Origin': 'http://evil.example'},
                        {'Origin': 'null'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request(path, payload, headers=headers)[0], 403)
        self.assertIn(self.request(path, payload, headers={'Content-Type': 'text/plain'})[0], (400, 415))
        self.assertEqual(self.request(path, raw=b'{invalid')[0], 400)
        self.assertEqual(self.request(path, raw=b'[]')[0], 400)
        before_upload = self.state()
        self.assertEqual(self.request('/api/orders/csv', {'csv_text': 'x' * (1024 * 1024 + 1)})[0], 413)
        self.assertEqual(self.api('health', expected=200)['status'], 'ok')
        after_upload = self.state()
        expected_metrics = dict(before_upload['metrics'])
        expected_metrics['rejected_inputs'] += 1
        self.assertEqual(after_upload['metrics'], expected_metrics)
        self.assertEqual(after_upload['revision'], before_upload['revision'])
        self.assertEqual(data(after_upload), data(before_upload))
        for key in ('historical_runs', 'incidents', 'check_results', 'audit_events'):
            self.assertEqual(after_upload[key], before_upload[key], key)
        self.api('pipeline/break', {'fault_type': 'unknown'}, 400)
        after = self.state()
        self.assertEqual(data(after), data(before))
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual(after['metrics']['faults_injected'], before['metrics']['faults_injected'])

    def test_clock_shift_and_real_ollama_connection_failure(self):
        before = self.state()
        self.api('monitor/run', {'clock_offset_minutes': 360, 'ollama_enabled': True})
        shifted = self.state()
        self.assertEqual(shifted['meta']['clock_offset_minutes'], 360)
        self.assertIs(shifted['meta']['ollama_enabled'], True)
        self.assertEqual(shifted['narrative']['mode'], 'degraded_fallback')
        self.assertTrue(shifted['narrative']['degraded_reason'])
        self.assertTrue(shifted['narrative']['text'])
        self.assertGreater(shifted['metrics']['monitoring_runs'], before['metrics']['monitoring_runs'])
        freshness = [i for i in shifted['incidents'] if i['fault_type'] == 'freshness']
        self.assertTrue(freshness)
        self.assertTrue(all(not i['recommended_template_id'] for i in freshness))
        self.assertTrue(any(c['status'] == 'fail' and 'freshness' in c['check_name'].lower()
                            for c in shifted['check_results']))
        self.api('monitor/run', {'clock_offset_minutes': 0, 'ollama_enabled': False})
        restored = self.state()
        self.assertEqual(restored['meta']['clock_offset_minutes'], 0)
        self.assertIs(restored['meta']['ollama_enabled'], False)
        self.assertEqual(restored['narrative']['mode'], 'offline_deterministic')
        self.assertEqual(restored['raw_orders_ingest'], before['raw_orders_ingest'])
        self.assertEqual(restored['stg_orders_validated'], before['stg_orders_validated'])

    def test_csv_accepts_batch_ids_at_128_utf8_bytes(self):
        for index, batch_id in enumerate(('A' * 128, 'é' * 64)):
            with self.subTest(case=index):
                self.assertEqual(len(batch_id.encode('utf-8')), 128)
                before = self.state()
                order_ids = [f'HTTP-LIMIT-{index}-{n}' for n in range(2)]
                csv_text = CSV_HEADER + ''.join(csv_row(oid) for oid in order_ids)
                result = self.api('orders/csv', {
                    'batch_id': batch_id, 'csv_text': csv_text,
                })
                self.assertEqual(result['batch_id'], batch_id)
                self.assertEqual(result['rows_ingested'], len(order_ids))
                after = self.state()
                self.assertGreater(after['revision'], before['revision'])
                self.assertEqual(result['revision'], after['revision'])
                self.assertEqual(after['metrics']['rejected_inputs'],
                                 before['metrics']['rejected_inputs'])
                self.assertEqual(after['metrics']['csv_rows_ingested'],
                                 before['metrics']['csv_rows_ingested'] + len(order_ids))
                batches = [b for b in after['expected_batches'] if b['batch_id'] == batch_id]
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0]['delivered_rows'], len(order_ids))
                for table in ('raw_orders_ingest', 'stg_orders_validated'):
                    imported = [r['order_id'] for r in after[table]
                                if r['batch_id'] == batch_id]
                    self.assertCountEqual(imported, order_ids)

    def test_csv_oversized_batch_ids_rejected_atomically(self):
        cases = (
            ('ascii', 'B' * 129, 129, 2),
            ('multibyte', 'é' * 64 + 'B', 129, 2),
            ('large', 'Z' * (256 * 1024), 256 * 1024, 12),
        )
        for name, batch_id, byte_count, count in cases:
            with self.subTest(case=name):
                self.assertEqual(len(batch_id.encode('utf-8')), byte_count)
                csv_text = CSV_HEADER + ''.join(
                    csv_row(f'HTTP-OVERSIZE-{name}-{n}') for n in range(count))
                payload = {'batch_id': batch_id, 'csv_text': csv_text}
                self.assertLess(len(json.dumps(payload).encode('utf-8')), 1024 * 1024)
                before = self.state()
                result = self.api('orders/csv', payload, 422)
                self.assertEqual(result['error']['code'], 'CSV_VALIDATION_FAILED')
                self.assertIsInstance(result['errors'], list)
                self.assertTrue(result['errors'])
                for error in result['errors']:
                    self.assertIsInstance(error, dict)
                    self.assertEqual(error['row'], 1)
                    self.assertIsInstance(error['message'], str)
                    self.assertIn('batch_id', error['message'])
                    self.assertIn('128', error['message'])
                    self.assertIn('byte', error['message'].lower())
                after = self.state()
                self.assertEqual(after['metrics']['rejected_inputs'],
                                 before['metrics']['rejected_inputs'] + 1)
                self.assertEqual(after['metrics']['csv_rows_ingested'],
                                 before['metrics']['csv_rows_ingested'])
                self.assertEqual(after['revision'], before['revision'])
                self.assertEqual(data(after), data(before))
                for key in ('historical_runs', 'incidents', 'check_results', 'audit_events'):
                    self.assertEqual(after[key], before[key], key)

    def test_csv_diagnostic_amplification_is_bounded_and_atomic(self):
        cases = (
            ('oversized', 'X' * 32768, 300),
            ('count_limit', 'source_note', 180),
            ('escaped_byte_limit', 'é' * 64, 180),
        )
        for name, column, count in cases:
            with self.subTest(case=name):
                header = CSV_HEADER.rstrip('\n') + ',' + column + '\n'
                valid = csv_row('HTTP-PREFIX').rstrip('\n') + ',safe\n'
                invalid = ''.join(
                    csv_row(f'HTTP-FORMULA-{n}').rstrip('\n') + ',=SUM(1)\n'
                    for n in range(count))
                payload = {'csv_text': header + valid + invalid}
                self.assertLess(len(payload['csv_text'].encode('utf-8')), 512 * 1024)
                self.assertLess(len(json.dumps(payload).encode('utf-8')), 1024 * 1024)
                before = self.state()
                status, headers, body = self.request('/api/orders/csv', payload)
                self.assertEqual(status, 422)
                self.assertEqual(headers.get_content_type(), 'application/json')
                self.assertLessEqual(len(body), 17 * 1024)
                result = json.loads(body)
                self.assertEqual(result['error']['code'], 'CSV_VALIDATION_FAILED')
                errors = result['errors']
                self.assertIsInstance(errors, list)
                self.assertTrue(errors)
                self.assertLessEqual(len(errors), 50)
                encoded = json.dumps(errors, separators=(',', ':')).encode('utf-8')
                self.assertLessEqual(len(encoded), 16 * 1024 + 1)
                for error in errors:
                    self.assertIsInstance(error['message'], str)
                    self.assertTrue(error['message'].strip())
                    self.assertLessEqual(len(error['message']), 256)
                omitted = result['omitted_errors']
                self.assertIs(type(omitted), int)
                if name == 'oversized':
                    self.assertEqual([e['row'] for e in errors], [1])
                    self.assertIn('column 9', errors[0]['message'].lower())
                    self.assertIn('128', errors[0]['message'])
                    self.assertIn('byte', errors[0]['message'].lower())
                    self.assertNotIn(column.encode('utf-8'), body)
                    self.assertEqual(omitted, 0)
                else:
                    self.assertEqual([e['row'] for e in errors],
                                     list(range(3, 3 + len(errors))))
                    for error in errors:
                        self.assertIn('formula', error['message'].lower())
                        self.assertIn(column, error['message'])
                    if name == 'count_limit':
                        self.assertEqual(len(errors), 50)
                    else:
                        self.assertLess(len(errors), 50)
                    self.assertGreater(omitted, 0)
                    self.assertEqual(omitted, count - len(errors))
                    self.assertIn(str(omitted), result['error']['message'])
                    self.assertIn('omitted', result['error']['message'].lower())
                self.assertEqual(self.api('health')['status'], 'ok')
                after = self.state()
                self.assertEqual(after['revision'], before['revision'])
                self.assertEqual(data(after), data(before))
                expected_metrics = dict(before['metrics'])
                expected_metrics['rejected_inputs'] += 1
                self.assertEqual(after['metrics'], expected_metrics)
                for key in ('historical_runs', 'incidents', 'check_results', 'audit_events'):
                    self.assertEqual(after[key], before[key], key)

    def test_formula_identifiers_rejected_atomically(self):
        initial = self.state()
        rejected = initial['metrics']['rejected_inputs']
        for field in ('order_id', 'customer_id', 'sku', 'batch_id'):
            for prefix in ('=', '+', '-', '@', '  =', '\t'):
                with self.subTest(field=field, prefix=prefix):
                    values = csv_row('HTTP-UNSAFE').rstrip('\n').split(',')
                    batch = 'HTTP-FORMULA'
                    unsafe = prefix + 'SUM(1)'
                    if field == 'batch_id':
                        batch = unsafe
                    else:
                        values[CSV_HEADER.strip().split(',').index(field)] = unsafe
                    payload = {'batch_id': batch, 'csv_text': CSV_HEADER +
                               csv_row('HTTP-SAFE') + ','.join(values) + '\n'}
                    result = self.api('orders/csv', payload, 422)
                    line = 1 if field == 'batch_id' else 3
                    self.assertTrue(any(error['row'] == line and field in error['message']
                                        for error in result['errors']), result)
                    rejected += 1
                    state = self.state()
                    self.assertEqual(state['metrics']['rejected_inputs'], rejected)
                    self.assertEqual(state['metrics']['csv_rows_ingested'],
                                     initial['metrics']['csv_rows_ingested'])
                    self.assertEqual(state['revision'], initial['revision'])
                    self.assertEqual(data(state), data(initial))

    def assert_usd_reporting(self, report, rows):
        verified = [r for r in rows if r['currency'] == 'USD' and r['schema_valid'] == 1
                    and r['unit_price_cents'] is not None]
        total = sum(r['quantity'] * r['unit_price_cents'] for r in verified)
        kpi = report['exec_finance_kpi']
        self.assertEqual(kpi['total_gmv_cents'], total)
        self.assertEqual(kpi['total_orders'], len(verified))
        self.assertEqual(kpi['active_customers'], len({r['customer_id'] for r in verified}))
        self.assertAlmostEqual(kpi['avg_order_value_cents'], total / len(verified))
        daily = {r['day']: r for r in report['mart_daily_revenue']}
        self.assertEqual(set(daily), {r['created_at'][:10] for r in verified})
        for day, record in daily.items():
            orders = [r for r in verified if r['created_at'][:10] == day]
            gross = sum(r['quantity'] * r['unit_price_cents'] for r in orders)
            self.assertEqual(record['order_count'], len(orders))
            self.assertEqual(record['distinct_orders'], len({r['order_id'] for r in orders}))
            self.assertEqual(record['gross_revenue_cents'], gross)
            self.assertAlmostEqual(record['avg_order_cents'], gross / len(orders))
        if 'mart_customer_ltv' in report:
            customers = {r['customer_id']: r for r in report['mart_customer_ltv']}
            self.assertEqual(set(customers), {r['customer_id'] for r in verified})
            for customer, record in customers.items():
                orders = [r for r in verified if r['customer_id'] == customer]
                self.assertEqual(record['order_count'], len(orders))
                self.assertEqual(record['lifetime_value_cents'],
                                 sum(r['quantity'] * r['unit_price_cents'] for r in orders))

    def test_mixed_currency_reporting_across_duplicate_repair(self):
        initial = self.state()
        csv_text = (CSV_HEADER + csv_row('HTTP-USD', 5000) +
                    csv_row('HTTP-EUR', 400000).replace(',USD,', ',EUR,') +
                    csv_row('HTTP-GBP', 350000).replace(',USD,', ',GBP,')
                    .replace('C-HTTP', 'C-GBP-ONLY'))
        self.api('orders/csv', {'batch_id': 'HTTP-MIXED', 'csv_text': csv_text})
        imported = self.state()
        rows = imported['stg_orders_validated']
        self.assertEqual({r['order_id']: r['currency'] for r in rows
                          if r['batch_id'] == 'HTTP-MIXED'},
                         {'HTTP-USD': 'USD', 'HTTP-EUR': 'EUR', 'HTTP-GBP': 'GBP'})
        self.assertEqual(imported['exec_finance_kpi']['total_gmv_cents'],
                         initial['exec_finance_kpi']['total_gmv_cents'] + 10000)
        self.assert_usd_reporting(imported, rows)
        incident, broken = self.break_pipeline('duplicate_ids')
        self.assert_usd_reporting(broken, broken['stg_orders_validated'])
        receipt = self.dry_run(incident)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        self.assert_usd_reporting(receipt['before'], broken['stg_orders_validated'])
        self.assert_usd_reporting(receipt['after'], rows)
        self.assertEqual(data(self.state()), data(broken))
        result = self.apply(incident, receipt)
        self.assert_usd_reporting(result['after'], rows)
        fixed = self.state()
        self.assertEqual(fixed['stg_orders_validated'], rows)
        self.assertEqual(fixed['raw_orders_ingest'], imported['raw_orders_ingest'])
        self.assert_usd_reporting(fixed, rows)
        self.assertEqual(fixed['mart_customer_ltv'], imported['mart_customer_ltv'])
        self.assertEqual(fixed['mart_daily_revenue'], imported['mart_daily_revenue'])

    def test_missing_delivery_marks_only_expected_day(self):
        initial = self.state()
        incident, broken = self.break_pipeline('missing_batch')
        batch_id = incident['evidence']['batch_id']
        self.assertEqual(incident['evidence']['order_ids'], [])
        batch = next(b for b in broken['expected_batches'] if b['batch_id'] == batch_id)
        due_day = batch['expected_by'][:10]
        original = {r['day']: r for r in initial['mart_daily_revenue']}
        self.assertTrue(set(original) - {due_day})

        def check_days(report):
            daily = {r['day']: r for r in report['mart_daily_revenue']}
            self.assertEqual(set(daily), set(original) | {due_day})
            self.assertEqual({day for day, row in daily.items()
                              if row['completeness_status'] == 'incomplete'}, {due_day})
            for day, row in original.items():
                expected = dict(row, completeness_status=(
                    'incomplete' if day == due_day else 'complete'))
                self.assertEqual(daily[day], expected)
            if due_day not in original:
                for key in ('order_count', 'distinct_orders', 'gross_revenue_cents'):
                    self.assertEqual(daily[due_day][key], 0)
            self.assertEqual(report['exec_finance_kpi']['health_flag'], 'incomplete')
            for key in ('total_orders', 'total_gmv_cents', 'active_customers'):
                self.assertEqual(report['exec_finance_kpi'][key], initial['exec_finance_kpi'][key])

        check_days(broken)
        receipt = self.dry_run(incident)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        check_days(receipt['before'])
        check_days(receipt['after'])
        self.assertEqual(data(self.state()), data(broken))
        self.apply(incident, receipt)
        fixed = self.state()
        check_days(fixed)
        for table in ('raw_orders_ingest', 'stg_orders_validated', 'mart_customer_ltv'):
            self.assertEqual(fixed[table], initial[table])
        self.api('monitor/run', {})
        check_days(self.state())

    def test_restart_after_clock_moves_backward_preserves_latest_observation(self):
        initial = self.state()
        instant = max(r['ingested_at'] for r in initial['raw_orders_ingest'])
        future = self.api('monitor/run', {'as_of': instant, 'clock_offset_minutes': 360})
        self.assertIs(future['healthy'], False)
        shifted = self.state()
        incident = next(i for i in shifted['incidents']
                        if i['fault_type'] == 'freshness' and i['status'] == 'open')
        self.assertEqual(incident['evidence']['lag_minutes'], 360)
        self.assertTrue(incident['ml_diagnosis']['predicted_class'])
        latest = self.api('monitor/run', {'as_of': instant, 'clock_offset_minutes': 60})
        self.assertIs(latest['healthy'], True)
        self.assertLess(latest['evaluated_at'], future['evaluated_at'])
        before = self.state()
        self.assertEqual(before['evaluated_at'], latest['evaluated_at'])
        self.assertEqual(before['meta']['clock_offset_minutes'], 60)
        self.assertEqual(before['metrics']['incidents_resolved'],
                         initial['metrics']['incidents_resolved'])
        detail = self.api(self.incident_path(incident))
        self.assertEqual(detail['status'], 'resolved')
        self.assertEqual(detail['evidence'], incident['evidence'])
        self.stop_server()
        self.start_server()
        restored = self.state()
        for key in ('revision', 'meta', 'metrics', 'audit_events', 'incidents',
                    'evaluated_at', 'healthy', 'lineage', 'narrative', 'check_results'):
            self.assertEqual(restored[key], before[key], key)
        self.assertIs(restored['healthy'], True)
        self.assertTrue(all(n['status'] == 'healthy' for n in restored['lineage']['nodes']))
        checks = [c for c in restored['check_results'] if c['check_name'] == 'freshness']
        self.assertEqual(checks[0]['run_at'], latest['evaluated_at'])
        self.assertEqual(checks[0]['status'], 'pass')
        self.assertEqual(float(checks[0]['observed_value']), 60)
        self.assertTrue(any(c['run_at'] == future['evaluated_at'] and c['status'] == 'fail'
                            for c in checks))
        persisted = self.api(self.incident_path(incident))
        self.assertEqual(persisted, detail)
        for key in ('evidence', 'ml_diagnosis', 'impacted_nodes'):
            self.assertEqual(persisted[key], incident[key])
            self.assertEqual(json.loads(persisted[key + '_json']), incident[key])

    def test_reset_restores_healthy_seed(self):
        initial = self.state()
        _, broken = self.break_pipeline('duplicate_ids')
        self.api('pipeline/reset', {})
        reset = self.state()
        self.assertGreater(reset['revision'], broken['revision'])
        rows = reset['stg_orders_validated']
        self.assertEqual(len(rows), len(initial['stg_orders_validated']))
        self.assertEqual(len(rows), len({r['order_id'] for r in rows}))
        self.assertTrue(all(r['schema_valid'] == 1 for r in rows))
        self.assertEqual(len(reset['historical_runs']), 16)
        self.assertEqual(reset['exec_finance_kpi']['total_gmv_cents'],
                         initial['exec_finance_kpi']['total_gmv_cents'])


if __name__ == '__main__':
    unittest.main()
