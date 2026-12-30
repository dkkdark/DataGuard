import json
import unittest
from collections import Counter

from dataguard import monitoring, remediation, storage


DUP = 'duplicate_ids'
REV = 'unusual_revenue'
STAGE = 'stg_orders_validated'
ARCHIVE = 'quarantined_orders'
KPI = 'exec_finance_kpi'
LIVE = ('revision', 'raw_orders_ingest', 'expected_batches', STAGE, ARCHIVE,
        'mart_daily_revenue', 'mart_customer_ltv', KPI, 'historical_runs')


def values(row):
    return row['unit_price_cents'], row['quantity']


def live(state):
    return {key: state[key] for key in LIVE}


def checks(result):
    return {row['check_name']: row['status'] for row in result['post_checks']}


class OverlappingRepairTests(unittest.TestCase):
    def setUp(self):
        self.conn = storage.init_db(':memory:')
        self.addCleanup(self.conn.close)
        self.seed = self.state()
        self.original = {r['order_id']: values(r) for r in self.seed[STAGE]}
        self.assertEqual(len(self.original), len(self.seed[STAGE]))
        self.assertTrue(self.original)
        self.assertTrue(monitoring.evaluate_snapshot(self.seed)['healthy'])
        storage.inject_fault(self.conn, DUP)
        replayed = self.state()[STAGE]
        counts = Counter(r['order_id'] for r in replayed)
        self.duplicates = {key for key, count in counts.items() if count > 1}
        self.assertGreater(len(self.duplicates), 1)
        for row in replayed:
            self.assertEqual(values(row), self.original[row['order_id']])
        fault = storage.inject_fault(self.conn, REV)
        self.overlap = fault['order_id']
        self.assertIn(self.overlap, self.duplicates)
        self.active = self.monitor()
        self.assertEqual(set(self.active), {DUP, REV})
        self.broken = self.state()
        copies = sorted((r for r in self.broken[STAGE]
                         if r['order_id'] == self.overlap), key=lambda r: r['stg_id'])
        self.assertEqual(len(copies), 2)
        self.corrupt, self.replay = copies
        self.assertGreater(self.corrupt['unit_price_cents'], 500000)
        self.assertEqual(values(self.replay), self.original[self.overlap])
        self.assertEqual(set(self.active[DUP]['evidence']['order_ids']), self.duplicates)
        self.assertEqual(self.active[REV]['evidence']['order_ids'], [self.overlap])

    def state(self):
        return storage.get_pipeline_snapshot(self.conn)

    def monitor(self):
        result = monitoring.run_monitoring_pass(self.conn)
        return {r['fault_type']: r for r in result['detected_incidents']}

    def incident(self, identifier):
        return next(r for r in self.state()['incidents'] if r['incident_id'] == identifier)

    def dry(self, fault):
        item = self.active[fault]
        template = {DUP: 'deduplicate_staging_orders',
                    REV: 'quarantine_revenue_outliers'}[fault]
        self.assertEqual(item['recommended_template_id'], template)
        before = self.state()
        receipt = remediation.dry_run_remediation(self.conn, item['incident_id'], template)
        after = self.state()
        self.assertEqual(live(after), live(before))
        self.assertEqual(receipt['revision'], before['revision'])
        self.assertEqual(receipt['incident_id'], item['incident_id'])
        self.assertEqual(receipt['template_id'], template)
        self.assertEqual(self.incident(item['incident_id'])['dry_run_receipt'], receipt)
        self.assertEqual(after['metrics']['dry_runs_executed'],
                         before['metrics']['dry_runs_executed'] + 1)
        self.assertEqual(after['metrics']['incidents_resolved'],
                         before['metrics']['incidents_resolved'])
        return receipt

    def apply(self, receipt):
        return remediation.apply_remediation(self.conn, receipt['incident_id'],
                                             receipt['template_id'], receipt['revision'])

    def conflict(self, receipt, code):
        with self.assertRaises(remediation.RemediationConflictError) as caught:
            self.apply(receipt)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.conn.in_transaction)

    def assert_recoverable(self, state):
        valid = {row['order_id'] for row in state[STAGE]
                 if row['schema_valid'] == 1 and row['currency'] == 'USD'
                 and values(row) == self.original.get(row['order_id'])}
        self.assertEqual(valid, set(self.original))
        self.assertEqual(state['raw_orders_ingest'], self.seed['raw_orders_ingest'])
        self.assertEqual(state['expected_batches'], self.seed['expected_batches'])

    def assert_archive(self, state, removed):
        archive = state[ARCHIVE]
        self.assertCountEqual([row['stg_id'] for row in archive], list(removed))
        originals = {row['stg_id']: row for row in self.broken[STAGE]}
        for row in archive:
            source = originals[row['stg_id']]
            self.assertEqual(row['order_id'], source['order_id'])
            self.assertEqual(row['batch_id'], source['batch_id'])
            self.assertTrue(row['reason'])
            self.assertTrue(row['quarantined_at'])
            evidence = json.loads(row['row_snapshot_json'])
            for key in ('stg_id', 'order_id', 'batch_id', 'unit_price_cents', 'quantity'):
                self.assertEqual(evidence[key], source[key])

    def test_unsafe_earliest_copy_deduplication_is_measured_and_refused(self):
        receipt = self.dry(DUP)
        self.assertIs(receipt['valid_for_approval'], False)
        reason = receipt['blocked_reason'].lower()
        self.assertRegex(reason, r'valid|recoverable|healthy|good|usable|uncorrupted')
        self.assertRegex(reason, r'copy|copies|replay|duplicate|representation|order|row')
        self.assertRegex(reason, r'discard|remove|delete|lose|loss|drop|preserv|retain|keep|quarantin|corrupt|invalid|outlier|price')
        before = self.broken['metrics']
        state = self.state()
        self.assertEqual(state['metrics']['false_repairs_blocked'],
                         before['false_repairs_blocked'] + 1)
        self.assertTrue(any(event['incident_id'] == receipt['incident_id']
                            and event['event_type'] == 'dry_run'
                            and event['details']['valid_for_approval'] is False
                            for event in state['audit_events']))
        self.conflict(receipt, 'UNVALIDATED_REPAIR')
        refused = self.state()
        self.assertEqual(live(refused), live(self.broken))
        self.assertEqual(refused['metrics']['false_repairs_blocked'],
                         before['false_repairs_blocked'] + 1)
        self.assertEqual(refused['metrics']['incidents_resolved'], before['incidents_resolved'])
        self.assertEqual({r['fault_type'] for r in refused['incidents']
                          if r['status'] == 'open'}, {DUP, REV})
        self.assert_recoverable(refused)

    def test_revenue_first_then_rechecked_dedup_restores_every_order(self):
        first = self.dry(REV)
        self.assertIs(first['valid_for_approval'], True, first['blocked_reason'])
        self.assertFalse(first['blocked_reason'])
        self.assertEqual(checks(first)['unit_price_bounds'], 'pass')
        self.assertEqual(checks(first)[DUP], 'fail')
        self.assertEqual(first['table_diffs'][STAGE],
                         {'before': len(self.broken[STAGE]), 'after': len(self.broken[STAGE]) - 1})
        self.assertEqual(first['table_diffs'][ARCHIVE], {'before': 0, 'after': 1})
        result = self.apply(first)
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(checks(result)[DUP], 'fail')
        self.assertEqual(checks(result)['unit_price_bounds'], 'pass')
        middle = self.state()
        self.assertEqual(middle['revision'], first['revision'] + 1)
        self.assertEqual(middle[STAGE], [r for r in self.broken[STAGE]
                                        if r['stg_id'] != self.corrupt['stg_id']])
        self.assert_recoverable(middle)
        self.assert_archive(middle, {self.corrupt['stg_id']})
        self.assertEqual(middle['metrics']['incidents_resolved'], 1)
        self.assertEqual(self.incident(first['incident_id'])['resolved_revision'], middle['revision'])
        prior_dup = self.active[DUP]['incident_id']
        self.active = self.monitor()
        self.assertEqual(set(self.active), {DUP})
        self.assertEqual(self.active[DUP]['incident_id'], prior_dup)
        self.assertEqual(set(self.active[DUP]['evidence']['order_ids']),
                         self.duplicates - {self.overlap})
        self.assertEqual(self.incident(prior_dup)['detection_revision'], middle['revision'])
        second = self.dry(DUP)
        self.assertIs(second['valid_for_approval'], True, second['blocked_reason'])
        self.assertEqual(second['revision'], middle['revision'])
        self.assertEqual(checks(second)[DUP], 'pass')
        self.assertEqual(checks(second)['unit_price_bounds'], 'pass')
        self.assertEqual(set(checks(second).values()), {'pass'})
        expected_gmv = sum(price * qty for price, qty in self.original.values())
        self.assertEqual(second['after'][KPI]['total_gmv_cents'], expected_gmv)
        self.assertEqual(second['after'][KPI]['total_orders'], len(self.original))
        result = self.apply(second)
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(set(checks(result).values()), {'pass'})
        self.assertEqual(self.monitor(), {})
        final = self.state()
        self.assertEqual(final['revision'], second['revision'] + 1)
        self.assert_recoverable(final)
        self.assertEqual(len(final[STAGE]), len(self.original))
        self.assertEqual({r['order_id']: values(r) for r in final[STAGE]}, self.original)
        self.assertIn(self.replay, final[STAGE])
        self.assertEqual(final['mart_daily_revenue'], self.seed['mart_daily_revenue'])
        self.assertEqual(final['mart_customer_ltv'], self.seed['mart_customer_ltv'])
        self.assertEqual(final[KPI]['total_orders'], len(self.original))
        self.assertEqual(final[KPI]['total_gmv_cents'], expected_gmv)
        self.assertEqual(final[KPI]['health_flag'], 'healthy')
        removed = {r['stg_id'] for r in self.broken[STAGE]} - {r['stg_id'] for r in final[STAGE]}
        self.assertEqual(len(removed), len(self.duplicates))
        self.assertIn(self.corrupt['stg_id'], removed)
        self.assert_archive(final, removed)
        self.assertEqual(final['metrics']['incidents_resolved'], 2)
        self.assertEqual(final['metrics']['false_repairs_blocked'], 0)
        self.assertEqual(final['metrics']['dry_runs_executed'], 2)
        for receipt in (first, second):
            incident = self.incident(receipt['incident_id'])
            self.assertEqual(incident['status'], 'resolved')
            self.assertEqual(incident['dry_run_receipt'], receipt)
        self.conflict(second, 'DUPLICATE_APPROVAL')
        self.assertEqual(live(self.state()), live(final))
        self.assertEqual(self.state()['metrics']['duplicate_approvals_refused'], 1)

    def test_safe_receipt_becomes_stale_after_unrelated_missing_delivery(self):
        receipt = self.dry(REV)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        missing = storage.inject_fault(self.conn, 'missing_batch')
        self.active = self.monitor()
        self.assertEqual(set(self.active), {DUP, REV, 'missing_batch'})
        before = self.state()
        self.conflict(receipt, 'STALE_REVISION')
        self.assertEqual(live(self.state()), live(before))
        self.assertEqual(self.state()['metrics']['stale_approvals_refused'], 1)
        current = self.dry(REV)
        self.assertIs(current['valid_for_approval'], True, current['blocked_reason'])
        self.assertEqual(checks(current)['missing_batch'], 'fail')
        self.apply(current)
        active = self.monitor()
        self.assertEqual(set(active), {DUP, 'missing_batch'})
        self.assertEqual(active['missing_batch']['evidence']['batch_id'], missing['batch_id'])
        after = self.state()
        self.assertEqual(after['expected_batches'], before['expected_batches'])
        self.assertEqual(after[KPI]['health_flag'], 'incomplete')
        self.assertEqual(after['raw_orders_ingest'], before['raw_orders_ingest'])
        self.assertIn(self.replay, after[STAGE])
        self.assert_archive(after, {self.corrupt['stg_id']})

    def test_live_recheck_rolls_back_if_quarantine_corrupts_surviving_replay(self):
        receipt = self.dry(REV)
        self.assertIs(receipt['valid_for_approval'], True, receipt['blocked_reason'])
        # Introduce a real SQLite side effect only after sandbox validation.
        self.conn.execute('''CREATE TRIGGER damage_replay AFTER DELETE ON stg_orders_validated
            WHEN OLD.unit_price_cents > 500000
            BEGIN
                UPDATE stg_orders_validated SET unit_price_cents = -1
                WHERE order_id = OLD.order_id;
            END''')
        self.conn.commit()
        before = self.state()
        self.conflict(receipt, 'POST_CHECK_FAILED')
        after = self.state()
        self.assertEqual(live(after), live(before))
        for key in ('incidents', 'audit_events', 'check_results', 'meta'):
            self.assertEqual(after[key], before[key], key)
        expected = dict(before['metrics'])
        expected['false_repairs_blocked'] += 1
        self.assertEqual(after['metrics'], expected)
        self.assert_recoverable(after)
        self.assertIn(self.corrupt, after[STAGE])
        self.assertIn(self.replay, after[STAGE])
        self.assertEqual(after[ARCHIVE], [])


if __name__ == '__main__':
    unittest.main()
