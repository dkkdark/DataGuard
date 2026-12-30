import copy
import json
import socket
import unittest

from dataguard import monitoring, remediation, storage


STAGE = 'stg_orders_validated'


class MonitoringCompletenessTests(unittest.TestCase):
    def setUp(self):
        self.conn = storage.init_db(':memory:')
        self.addCleanup(self.conn.close)
        self.seed = storage.get_pipeline_snapshot(self.conn)

    def assert_check(self, result, name, status, count):
        checks = [c for c in result['checks'] if c['check_name'] == name]
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]['status'], status)
        self.assertEqual(int(checks[0]['observed_value']), count)
        return checks[0]

    def assert_quantity(self, result, row, valid):
        self.assertIs(result['healthy'], valid)
        check = self.assert_check(result, 'quantity_positive',
                                  'pass' if valid else 'fail', int(not valid))
        self.assertEqual(check['target_node'], STAGE)
        incidents = result['detected_incidents']
        if valid:
            self.assertEqual(incidents, [])
            return
        self.assertEqual([i['fault_type'] for i in incidents], ['invalid_quantity'])
        item = incidents[0]
        self.assertEqual(item['root_cause_node'], STAGE)
        self.assertIsNone(item['recommended_template_id'])
        self.assertEqual(item['evidence']['affected_count'], 1)
        self.assertEqual(item['evidence']['sample_rows'], [row])

    def test_quantity_contract_on_copied_snapshots(self):
        cases = [(1, True), (1000, True), (1001, False), (0, False),
                 (-1, False), (1.5, False), ('2', False), (None, False),
                 (True, False), (False, False)]
        for quantity, valid in cases:
            with self.subTest(quantity=quantity):
                state = copy.deepcopy(self.seed)
                state[STAGE][0]['quantity'] = quantity
                original = copy.deepcopy(state)
                result = monitoring.evaluate_snapshot(state)
                self.assertEqual(state, original)
                self.assert_quantity(result, original[STAGE][0], valid)

    def test_persisted_quantity_boundaries_and_corrected_recheck(self):
        # SQLite integer affinity converts numeric strings and booleans to integers.
        cases = [(1, True), (1000, True), (1001, False), (0, False),
                 (-2, False), (1.5, False), ('invalid', False),
                 (None, False), (1000, True)]
        identifier = self.seed[STAGE][0]['stg_id']
        for quantity, valid in cases:
            with self.subTest(quantity=quantity):
                with self.conn:
                    self.conn.execute('UPDATE stg_orders_validated SET quantity=? WHERE stg_id=?',
                                      (quantity, identifier))
                    revision = storage.bump_revision(self.conn)
                # Isolate the staging contract from independent aggregate anomalies.
                expected = dict(self.conn.execute(
                    'SELECT * FROM stg_orders_validated WHERE stg_id=?',
                    (identifier,)).fetchone())
                result = monitoring.run_monitoring_pass(self.conn)
                self.assert_quantity(result, expected, valid)
                self.assertFalse(self.conn.in_transaction)
                checks = self.conn.execute(
                    'SELECT status, observed_value FROM check_results '
                    'WHERE revision=? AND check_name=?',
                    (revision, 'quantity_positive')).fetchall()
                self.assertEqual([tuple(c) for c in checks],
                                 [('pass', '0')] if valid else [('fail', '1')])
                active = self.conn.execute(
                    "SELECT * FROM incidents WHERE fault_type='invalid_quantity' "
                    "AND status='open'").fetchall()
                self.assertEqual(len(active), int(not valid))
                if not valid:
                    item = active[0]
                    self.assertIsNone(item['recommended_template_id'])
                    self.assertEqual(item['detection_revision'], revision)
                    self.assertEqual(item['incident_id'],
                                     result['detected_incidents'][0]['incident_id'])
                    self.assertEqual(json.loads(item['evidence_json'])['sample_rows'],
                                     [expected])
                stored = self.conn.execute(
                    'SELECT quantity FROM stg_orders_validated WHERE stg_id=?',
                    (identifier,)).fetchone()[0]
                self.assertEqual(stored, quantity)

    def assert_passing(self, result):
        self.assertIs(result['healthy'], True)
        self.assertEqual(result['detected_incidents'], [])
        self.assertIsInstance(result['checks'], list)
        self.assert_check(result, 'missing_batch', 'pass', 0)
        self.assertTrue(all(c['status'] == 'pass' for c in result['checks']))
        narrative = result['narrative']
        for field in ('mode', 'text', 'degraded_reason'):
            self.assertIsInstance(narrative[field], str)
        return narrative

    def test_complete_seed_retains_ordinary_success_message(self):
        self.assertEqual(self.seed['exec_finance_kpi']['health_flag'], 'healthy')
        for result in (monitoring.evaluate_snapshot(self.seed),
                       monitoring.run_monitoring_pass(self.conn)):
            narrative = self.assert_passing(result)
            self.assertEqual(narrative['mode'], 'offline_deterministic')
            self.assertEqual(narrative['text'], 'All monitored checks passed.')
            self.assertEqual(narrative['degraded_reason'], '')

    def quarantine_missing_delivery(self):
        injected = storage.inject_fault(self.conn, 'missing_batch')
        broken = monitoring.run_monitoring_pass(self.conn)
        self.assertIs(broken['healthy'], False)
        self.assert_check(broken, 'missing_batch', 'fail', 1)
        incidents = [i for i in broken['detected_incidents']
                     if i['fault_type'] == 'missing_batch']
        self.assertEqual(len(incidents), 1)
        incident = incidents[0]
        template = 'quarantine_missing_source_batch'
        self.assertEqual(incident['recommended_template_id'], template)
        self.assertEqual(incident['evidence']['batch_id'], injected['batch_id'])
        receipt = remediation.dry_run_remediation(
            self.conn, incident['incident_id'], template)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        self.assertEqual(receipt['after']['exec_finance_kpi']['health_flag'], 'incomplete')
        self.assertEqual(self.conn.execute(
            'SELECT resolution_state FROM expected_batches WHERE batch_id=?',
            (injected['batch_id'],)).fetchone()[0], 'open')
        applied = remediation.apply_remediation(
            self.conn, incident['incident_id'], template, receipt['revision'])
        self.assertEqual(applied['status'], 'resolved')
        state = storage.get_pipeline_snapshot(self.conn)
        delivery = next(b for b in state['expected_batches']
                        if b['batch_id'] == injected['batch_id'])
        self.assertEqual(delivery['resolution_state'], 'quarantined_missing_source')
        self.assertEqual(delivery['delivered_rows'], 0)
        self.assertGreater(delivery['expected_min_rows'], 0)
        self.assertEqual(state['exec_finance_kpi']['health_flag'], 'incomplete')
        self.assertIn(delivery['expected_by'][:10],
                      [r['day'] for r in state['mart_daily_revenue']
                       if r['completeness_status'] == 'incomplete'])
        for table in ('raw_orders_ingest', STAGE):
            self.assertEqual(state[table], self.seed[table])
        self.assertEqual(state['exec_finance_kpi']['total_gmv_cents'],
                         self.seed['exec_finance_kpi']['total_gmv_cents'])

    def assert_incomplete_warning(self, result, mode):
        narrative = self.assert_passing(result)
        self.assertEqual(narrative['mode'], mode)
        text = narrative['text'].lower()
        self.assertRegex(text, r'\bchecks?\b[^.!?]*\bpass(?:ed|ing)?\b|\bpassing checks?\b')
        self.assertRegex(text, r'\b(?:revenue|reporting|reports?|gmv)\b[^.!?]*\bincomplete\b|\bincomplete\b[^.!?]*\b(?:revenue|reporting|reports?|gmv)\b')
        if mode == 'degraded_fallback':
            self.assertTrue(narrative['degraded_reason'].strip())
        else:
            self.assertEqual(narrative['degraded_reason'], '')

    def test_quarantine_clears_checks_but_preserves_offline_warning(self):
        self.quarantine_missing_delivery()
        state = storage.get_pipeline_snapshot(self.conn)
        direct = monitoring.evaluate_snapshot(state)
        persisted = monitoring.run_monitoring_pass(self.conn)
        for path, result in [('snapshot', direct), ('persisted', persisted)]:
            with self.subTest(path=path):
                self.assert_incomplete_warning(result, 'offline_deterministic')
        self.assertEqual(direct['narrative'], persisted['narrative'])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM incidents WHERE status='open'").fetchone()[0], 0)

    def test_unavailable_ollama_preserves_quarantine_warning_on_both_paths(self):
        self.quarantine_missing_delivery()
        storage.set_runtime_options(self.conn, ollama_enabled=True)
        state = storage.get_pipeline_snapshot(self.conn)
        # Reserve a private port without listening so connections are refused.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
            reserved.bind(('127.0.0.1', 0))
            endpoint = 'http://127.0.0.1:%d/api/generate' % reserved.getsockname()[1]
            direct = monitoring.evaluate_snapshot(state, ollama_endpoint=endpoint)
            persisted = monitoring.run_monitoring_pass(self.conn, ollama_endpoint=endpoint)
        for path, result in [('snapshot', direct), ('persisted', persisted)]:
            with self.subTest(path=path):
                self.assert_incomplete_warning(result, 'degraded_fallback')
        offline = copy.deepcopy(state)
        offline['meta']['ollama_enabled'] = False
        expected = monitoring.evaluate_snapshot(offline)['narrative']['text']
        self.assertEqual(direct['narrative']['text'], expected)
        self.assertEqual(persisted['narrative']['text'], expected)


if __name__ == '__main__':
    unittest.main()
