"""Inspectable SQLite repairs with isolated validation and explicit approval."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone


class RemediationError(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status
        super().__init__(code)


class RemediationConflictError(RemediationError):
    def __init__(self, code='UNVALIDATED_REPAIR', status=409):
        super().__init__(code, status)


_FAULTS = {
    'normalize_schema_drift_v2': 'schema_drift',
    'deduplicate_staging_orders': 'duplicate_ids',
    'quarantine_revenue_outliers': 'unusual_revenue',
    'quarantine_missing_source_batch': 'missing_batch',
}
_LABELS = {
    'normalize_schema_drift_v2': 'Normalize legacy USD prices',
    'deduplicate_staging_orders': 'Keep the earliest staged order',
    'quarantine_revenue_outliers': 'Quarantine out-of-range prices',
    'quarantine_missing_source_batch': 'Mark missing delivery incomplete',
}
ALLOWED_TEMPLATES = frozenset(_FAULTS)
_TABLES = ('raw_orders_ingest', 'expected_batches', 'stg_orders_validated',
           'quarantined_orders', 'mart_daily_revenue', 'mart_customer_ltv',
           'exec_finance_kpi')

_NORMALIZE = '''UPDATE stg_orders_validated
SET unit_price_cents = CAST(ROUND(CAST((
    SELECT r.legacy_price_usd FROM raw_orders_ingest AS r
    WHERE r.batch_id = stg_orders_validated.batch_id
      AND r.order_id = stg_orders_validated.order_id
      AND r.legacy_currency_code = 'USD'
      AND r.legacy_price_usd IS NOT NULL
) AS REAL) * 100) AS INTEGER),
    currency = 'USD', schema_valid = 1,
    validation_note = 'Normalized legacy USD price'
WHERE stg_id = :stg_id AND schema_valid = 0 AND unit_price_cents IS NULL'''
_ARCHIVE = '''INSERT INTO quarantined_orders
    (stg_id, batch_id, order_id, reason, row_snapshot_json, quarantined_at)
SELECT stg_id, batch_id, order_id, :reason, :snapshot, :now
FROM stg_orders_validated WHERE stg_id = :stg_id'''
_DELETE = 'DELETE FROM stg_orders_validated WHERE stg_id = :stg_id'
_MISSING = '''UPDATE expected_batches
SET resolution_state = 'quarantined_missing_source'
WHERE batch_id = :batch_id AND delivered_rows = 0
  AND expected_min_rows > 0 AND resolution_state = 'open' '''
_REPAIRS = {
    'normalize_schema_drift_v2': (_NORMALIZE,),
    'deduplicate_staging_orders': (_ARCHIVE, _DELETE),
    'quarantine_revenue_outliers': (_ARCHIVE, _DELETE),
    'quarantine_missing_source_batch': (_MISSING,),
}

# Keep monetary aggregates in a single currency and preserve missing days.
_VERIFIED = "schema_valid = 1 AND unit_price_cents IS NOT NULL AND currency = 'USD'"
_INCOMPLETE_BATCH = """(resolution_state = 'quarantined_missing_source'
    OR (resolution_state = 'open'
        AND delivered_rows < expected_min_rows
        AND julianday(expected_by) <= julianday(:now,
            COALESCE((SELECT value FROM pipeline_meta
                      WHERE key = 'clock_offset_minutes'), '0') || ' minutes')))"""
_REBUILD = (
    'DELETE FROM mart_daily_revenue',
    '''INSERT INTO mart_daily_revenue
       (day, order_count, distinct_orders, gross_revenue_cents,
        avg_order_cents, completeness_status)
    SELECT date(created_at), COUNT(*), COUNT(DISTINCT order_id),
           SUM(quantity * unit_price_cents), AVG(quantity * unit_price_cents), 'complete'
    FROM stg_orders_validated WHERE ''' + _VERIFIED + '''
    GROUP BY date(created_at)''',
    '''INSERT INTO mart_daily_revenue
       (day, order_count, distinct_orders, gross_revenue_cents,
        avg_order_cents, completeness_status)
    SELECT DISTINCT date(expected_by), 0, 0, 0, NULL, 'incomplete'
    FROM expected_batches AS b
    WHERE ''' + _INCOMPLETE_BATCH + '''
      AND date(expected_by) IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM mart_daily_revenue AS m
                      WHERE m.day = date(b.expected_by))''',
    '''UPDATE mart_daily_revenue SET completeness_status = 'incomplete'
    WHERE day IN (SELECT date(expected_by) FROM expected_batches
                  WHERE ''' + _INCOMPLETE_BATCH + ''')''',
    'DELETE FROM mart_customer_ltv',
    '''INSERT INTO mart_customer_ltv
       (customer_id, order_count, lifetime_value_cents, last_order_at)
    SELECT customer_id, COUNT(*), SUM(quantity * unit_price_cents), MAX(created_at)
    FROM stg_orders_validated WHERE ''' + _VERIFIED + ''' GROUP BY customer_id''',
    'DELETE FROM exec_finance_kpi',
    '''INSERT INTO exec_finance_kpi
       (kpi_id, total_orders, total_gmv_cents, avg_order_value_cents,
        active_customers, health_flag, updated_at)
    SELECT 'main', COUNT(*), COALESCE(SUM(quantity * unit_price_cents), 0),
           COALESCE(AVG(quantity * unit_price_cents), 0), COUNT(DISTINCT customer_id),
           CASE WHEN EXISTS (SELECT 1 FROM mart_daily_revenue
                             WHERE completeness_status = 'incomplete')
                THEN 'incomplete' ELSE 'healthy' END, :now
    FROM stg_orders_validated WHERE ''' + _VERIFIED,
)


def _sql(template_id):
    return ';\n\n'.join(_REPAIRS[template_id] + _REBUILD) + ';'


def list_templates():
    return [{'id': key, 'template_id': key, 'label': _LABELS[key],
             'fault_type': fault, 'sql': _sql(key)}
            for key, fault in _FAULTS.items()]


def _now():
    return datetime.now(timezone.utc).isoformat()


def _increment(conn, key):
    conn.execute('''UPDATE metrics_counters SET metric_value = metric_value + 1
                    WHERE metric_key = ?''', (key,))


def _record_counter(conn, key):
    owned = not conn.in_transaction
    try:
        _increment(conn, key)
        if owned:
            conn.commit()
    except Exception:
        if owned:
            conn.rollback()
        raise


def validate_template_request(payload, conn=None):
    valid = (isinstance(payload, dict)
             and set(payload) <= {'template_id', 'revision'}
             and isinstance(payload.get('template_id'), str)
             and payload['template_id'] in ALLOWED_TEMPLATES
             and ('revision' not in payload or
                  (type(payload['revision']) is int and payload['revision'] >= 0)))
    if not valid:
        if conn is not None:
            _record_counter(conn, 'rejected_inputs')
        raise RemediationError('INVALID_TEMPLATE_REQUEST')
    return payload['template_id']


@contextmanager
def _write(conn):
    if conn.in_transaction:
        raise RemediationConflictError('TRANSACTION_IN_PROGRESS')
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _revision(conn):
    return int(conn.execute("SELECT value FROM pipeline_meta WHERE key='data_revision'").fetchone()[0])


def _rows(conn, sql, args=()):
    cursor = conn.execute(sql, args)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _incident(conn, incident_id):
    rows = _rows(conn, 'SELECT * FROM incidents WHERE incident_id = ?', (incident_id,))
    if not rows:
        raise RemediationError('INCIDENT_NOT_FOUND', 404)
    return rows[0]


def _json_object(value):
    try:
        result = json.loads(value or '{}')
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def _snapshot(conn):
    counts = {table: conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
              for table in _TABLES}
    kpi = _rows(conn, 'SELECT * FROM exec_finance_kpi ORDER BY kpi_id LIMIT 1')
    return {'row_counts': counts, 'exec_finance_kpi': kpi[0] if kpi else {},
            'mart_daily_revenue': _rows(conn, 'SELECT * FROM mart_daily_revenue ORDER BY day')}


def _audit(conn, incident_id, revision, event, summary, details):
    conn.execute('''INSERT INTO audit_events
        (created_at, revision, event_type, actor, incident_id, summary, details_json)
        VALUES (?, ?, ?, 'local_user', ?, ?, ?)''',
        (_now(), revision, event, incident_id, summary, json.dumps(details)))


def _targets(conn, incident, template_id):
    evidence = _json_object(incident['evidence_json'])
    batch = evidence.get('batch_id')
    ids = evidence.get('order_ids')
    if (_FAULTS[template_id] != incident['fault_type']
            or not isinstance(batch, str) or not batch.strip()):
        return []
    if template_id == 'quarantine_missing_source_batch':
        if 'order_ids' in evidence and ids != []:
            return []
        return _rows(conn, '''SELECT batch_id FROM expected_batches
            WHERE delivered_rows = 0 AND expected_min_rows > 0
              AND resolution_state = 'open' AND date(expected_by) IS NOT NULL
              AND batch_id = ?''', (batch,))

    if (not isinstance(ids, list) or not ids
            or not all(isinstance(item, str) and item.strip() for item in ids)
            or len(set(ids)) != len(ids)):
        return []
    allowed = set(ids)

    predicates = {
        'normalize_schema_drift_v2': 'schema_valid = 0 AND unit_price_cents IS NULL',
        'deduplicate_staging_orders': '''EXISTS (SELECT 1 FROM stg_orders_validated AS first_row
            WHERE first_row.order_id = s.order_id AND first_row.stg_id < s.stg_id)''',
        'quarantine_revenue_outliers': '(unit_price_cents > 500000 OR unit_price_cents < 0)',
    }
    rows = _rows(conn, 'SELECT s.* FROM stg_orders_validated AS s WHERE '
                 + predicates[template_id] + ' AND s.batch_id = ? ORDER BY s.stg_id',
                 (batch,))
    rows = [row for row in rows if row['order_id'] in allowed]
    if {row['order_id'] for row in rows} != allowed:
        return []
    # Only deduplication intentionally selects multiple copies of one order.
    if template_id != 'deduplicate_staging_orders' and len(rows) != len(allowed):
        return []
    if template_id == 'normalize_schema_drift_v2':
        valid = []
        for row in rows:
            prices = conn.execute('''SELECT legacy_price_usd FROM raw_orders_ingest
                WHERE batch_id = ? AND order_id = ? AND legacy_currency_code = 'USD'
                  AND legacy_price_usd IS NOT NULL''',
                (row['batch_id'], row['order_id'])).fetchall()
            if len(prices) != 1:
                return []
            price = str(prices[0][0])
            if not re.fullmatch(r'[0-9]{1,7}(?:\.[0-9]{1,2})?', price) or Decimal(price) > 5000:
                return []
            valid.append(row)
        return valid
    return rows


def _valid_copy(row):
    price = row['unit_price_cents']
    quantity = row['quantity']
    return (row['schema_valid'] == 1 and type(price) is int
            and 0 <= price <= 500000 and type(quantity) is int and quantity > 0)


def _repair_groups(conn, targets):
    # Read every copy, including the earliest row omitted by the delete targets.
    groups = {row['order_id']: [] for row in targets}
    for order_id in groups:
        groups[order_id] = _rows(conn, '''SELECT * FROM stg_orders_validated
            WHERE order_id = ? ORDER BY stg_id''', (order_id,))
    return groups


def _survivor_failure(conn, template_id, groups, targets):
    removed = {row['stg_id'] for row in targets}
    current = _repair_groups(conn, targets)
    for order_id, copies in groups.items():
        expected = [row for row in copies if row['stg_id'] not in removed]
        if current[order_id] != expected:
            return 'The repair changed or removed an order copy outside its approved targets.'
        if template_id != 'deduplicate_staging_orders':
            continue
        if len(expected) != 1 or expected[0] != copies[0]:
            return 'Duplicate copies do not identify a unique earliest order to retain.'
        survivor = expected[0]
        if not _valid_copy(survivor):
            return ('Deduplication would retain an invalid earliest order and could discard '
                    'a valid replay. Resolve price or schema violations first, then recheck.')
        fields = ('batch_id', 'customer_id', 'sku', 'quantity', 'unit_price_cents',
                  'currency', 'status', 'created_at')
        for row in copies[1:]:
            if row['batch_id'] != survivor['batch_id']:
                return 'Duplicate order copies span batches. Verify the source before removing rows.'
            if _valid_copy(row) and any(row[key] != survivor[key] for key in fields):
                return ('Valid duplicate copies disagree on order details. Verify the source '
                        'before discarding a potentially correct replay.')
    return ''


def _execute(conn, targets, template_id):
    if not targets:
        return []
    now = _now()
    for row in targets:
        params = dict(row, now=now, reason=_FAULTS[template_id],
                      snapshot=json.dumps(row, ensure_ascii=False))
        for statement in _REPAIRS[template_id]:
            cursor = conn.execute(statement, params)
            if cursor.rowcount != 1:
                raise RemediationConflictError('TARGET_CHANGED')
    for statement in _REBUILD:
        conn.execute(statement, {'now': now})
    return [{'batch_id': row['batch_id'], 'stg_id': row.get('stg_id'),
             'order_id': row.get('order_id')} for row in targets]


def _default_validator(conn):
    from .monitoring import evaluate_snapshot
    from .storage import get_pipeline_snapshot
    state = get_pipeline_snapshot(conn)
    state['meta'] = dict(state.get('meta', {}), ollama_enabled=False)
    return evaluate_snapshot(state)


def _failures(result):
    return {(check.get('check_name'), check.get('target_node'))
            for check in result['checks'] if check.get('status') != 'pass'}


def _nonnegative_number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def _unchanged_or_improved(previous, current):
    if previous == current:
        return True
    old = _nonnegative_number(previous)
    new = _nonnegative_number(current)
    return old is not None and new is not None and new <= old


def _complete_evaluation(result):
    if not isinstance(result, dict) or type(result.get('healthy')) is not bool:
        return False
    checks = result.get('checks')
    incidents = result.get('detected_incidents')
    if not isinstance(checks, list) or not checks or not isinstance(incidents, list):
        return False
    for check in checks:
        if not isinstance(check, dict) or check.get('status') not in ('pass', 'fail'):
            return False
        if not all(isinstance(check.get(key), str) and check[key].strip()
                   for key in ('check_name', 'target_node')):
            return False
        if any(isinstance(check.get(key), (dict, list))
               for key in ('category', 'threshold_spec')):
            return False
    for item in incidents:
        if not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) and item[key].strip()
                for key in ('fault_type', 'root_cause_node')):
            return False
        evidence = item.get('evidence', {})
        if not isinstance(evidence, dict):
            return False
        if 'batch_id' in evidence and not isinstance(evidence['batch_id'], str):
            return False
        for key in ('order_ids', 'batch_ids', 'stg_ids'):
            if key in evidence and (not isinstance(evidence[key], list) or any(
                    type(value) not in (str, int) for value in evidence[key])):
                return False
    return result['healthy'] == (not incidents and not _failures(result))


def _check_key(check):
    return (check['check_name'], check['target_node'],
            check.get('category'), check.get('threshold_spec'))


def _worsened(before, after):
    # Every baseline check must still run under the same contract.
    if Counter(map(_check_key, before['checks'])) - Counter(map(_check_key, after['checks'])):
        return True

    def incident_key(item):
        evidence = item.get('evidence', {})
        return (item['fault_type'], item['root_cause_node'], evidence.get('batch_id'))

    old_incidents = before['detected_incidents']
    new_incidents = after['detected_incidents']
    if Counter(map(incident_key, new_incidents)) - Counter(map(incident_key, old_incidents)):
        return True

    # Equal counts can conceal a newly affected order or batch.
    def affected_rows(items):
        identities = Counter()
        for item in items:
            evidence = item.get('evidence', {})
            for field in ('order_ids', 'batch_ids', 'stg_ids'):
                for value in evidence.get(field, []):
                    identities[incident_key(item), field, value] += 1
        return identities

    if affected_rows(new_incidents) - affected_rows(old_incidents):
        return True

    def evidence_counts(items):
        counts = {}
        for item in items:
            evidence = item.get('evidence') or {}
            if not isinstance(evidence, dict):
                continue
            key = incident_key(item)
            for field in ('count', 'affected_count', 'violation_count'):
                if field in evidence:
                    counts.setdefault((key, field), []).append(evidence[field])
        return counts

    old_counts = evidence_counts(old_incidents)
    for key, values in evidence_counts(new_incidents).items():
        previous = old_counts.get(key, [])
        if len(values) > len(previous):
            return True
        if any(not _unchanged_or_improved(old, new)
               for old, new in zip(previous, values)):
            return True

    def failed_checks(result):
        groups = {}
        for check in result['checks']:
            if check.get('status') == 'pass':
                continue
            key = _check_key(check)
            groups.setdefault(key, []).append(check.get('observed_value'))
        return groups

    baseline = failed_checks(before)
    for key, values in failed_checks(after).items():
        previous = baseline.get(key, [])
        if len(values) > len(previous):
            return True
        for old, new in zip(previous, values):
            if old == new:
                continue
            # A zero-tolerance count can decrease safely. Other changed
            # measurements need an explicit direction before approval.
            duplicate_count = key == ('duplicate_ids', 'stg_orders_validated',
                                      'uniqueness', '0 repeated IDs')
            if not duplicate_count and _nonnegative_number(key[3]) != 0:
                return True
            if not _unchanged_or_improved(old, new):
                return True
    return False


def _target_contract_cleared(incident, before, after):
    fault = incident['fault_type']
    other_faults = {item['fault_type'] for item in before['detected_incidents']
                    if item['fault_type'] != fault}
    required = Counter()
    for check in before['checks']:
        if check['status'] != 'fail':
            continue
        name = check['check_name']
        owner = check.get('fault_type')
        # Contracts can fail downstream. Exempt only checks clearly tied
        # to another baseline incident, regardless of the node checked.
        if owner != fault and name != fault:
            if isinstance(owner, str) and owner in other_faults:
                continue
            if owner is None and name in other_faults:
                continue
        required[_check_key(check)] += 1
    if not required:
        return False

    passed = Counter(_check_key(check) for check in after['checks']
                     if check['status'] == 'pass')
    failed = {_check_key(check) for check in after['checks']
              if check['status'] == 'fail'}
    return not (required - passed) and not failed.intersection(required)


def _verdict(incident, template_id, targets, before, after):
    fault = incident['fault_type']
    if _FAULTS[template_id] != fault:
        return 'The selected repair does not match this incident.'
    if not targets:
        return 'Incident evidence does not uniquely identify all eligible repair targets.'
    if not _complete_evaluation(before) or not _complete_evaluation(after):
        return 'Monitoring returned incomplete or inconsistent validation evidence.'
    previous = {item.get('fault_type') for item in before['detected_incidents']}
    current = {item.get('fault_type') for item in after['detected_incidents']}
    if fault in current:
        return 'The target incident remains detectable after repair.'
    if fault not in previous:
        return 'Monitoring could not confirm the original incident before repair.'
    if current - previous or _failures(after) - _failures(before):
        return 'The repair introduced a new monitoring violation.'
    if _worsened(before, after):
        return 'The repair worsened an existing violation or its safety could not be verified.'
    if not _target_contract_cleared(incident, before, after):
        return 'Monitoring could not verify that the target contract passed after repair.'
    if not after.get('healthy') and not current:
        return 'Post-repair monitoring could not verify recovery.'
    return ''


def _candidate(conn, incident, template_id, validator):
    before = _snapshot(conn)
    baseline = validator(conn)
    rows = _targets(conn, incident, template_id)
    groups = {}
    if template_id in ('deduplicate_staging_orders', 'quarantine_revenue_outliers'):
        groups = _repair_groups(conn, rows)
    targets = _execute(conn, rows, template_id)
    result = validator(conn)
    reason = _survivor_failure(conn, template_id, groups, targets) if groups else ''
    if not reason:
        reason = _verdict(incident, template_id, targets, baseline, result)
    after = _snapshot(conn)
    return {'incident_id': incident['incident_id'], 'template_id': template_id,
            'revision': _revision(conn), 'sql': _sql(template_id),
            'before': before, 'after': after, 'targets': targets,
            'table_diffs': {name: {'before': before['row_counts'][name],
                                   'after': after['row_counts'][name]}
                            for name in _TABLES},
            'post_checks': (result['checks'] if isinstance(result, dict)
                            and isinstance(result.get('checks'), list) else []),
            'valid_for_approval': not reason,
            'blocked_reason': reason}


def dry_run_remediation(conn, incident_id, template_id, validator_fn=None):
    validate_template_request({'template_id': template_id}, conn)
    # SQLite backup cannot progress while this connection holds a write transaction.
    if conn.in_transaction:
        raise RemediationConflictError('TRANSACTION_IN_PROGRESS')
    with closing(sqlite3.connect(':memory:')) as sandbox:
        sandbox.row_factory = sqlite3.Row
        conn.backup(sandbox)
        incident = _incident(sandbox, incident_id)
        if incident['status'] == 'resolved':
            raise RemediationConflictError('DUPLICATE_APPROVAL')
        receipt = _candidate(sandbox, incident, template_id, validator_fn or _default_validator)
    with _write(conn):
        live = _incident(conn, incident_id)
        if live['status'] == 'resolved':
            raise RemediationConflictError('DUPLICATE_APPROVAL')
        if _revision(conn) != receipt['revision'] or live['evidence_json'] != incident['evidence_json']:
            raise RemediationConflictError('STALE_REVISION')
        conn.execute('''UPDATE incidents SET dry_run_receipt_json = ?, updated_at = ?
                        WHERE incident_id = ?''', (json.dumps(receipt), _now(), incident_id))
        _increment(conn, 'dry_runs_executed')
        if not receipt['valid_for_approval']:
            _increment(conn, 'false_repairs_blocked')
        _audit(conn, incident_id, receipt['revision'], 'dry_run',
               receipt['blocked_reason'] or 'Sandbox validation passed',
               {'template_id': template_id, 'valid_for_approval': receipt['valid_for_approval'],
                'table_diffs': receipt['table_diffs'],
                'receipt': receipt})
    return receipt


def apply_remediation(conn, incident_id, template_id, expected_revision, validator_fn=None):
    validate_template_request({'template_id': template_id, 'revision': expected_revision}, conn)
    try:
        with _write(conn):
            incident = _incident(conn, incident_id)
            if incident['status'] == 'resolved' or incident['resolved_revision'] is not None:
                raise RemediationConflictError('DUPLICATE_APPROVAL')
            revision = _revision(conn)
            if expected_revision != revision:
                raise RemediationConflictError('STALE_REVISION')
            receipt = _json_object(incident['dry_run_receipt_json'])
            if (receipt.get('valid_for_approval') is not True
                    or receipt.get('incident_id') != incident_id
                    or receipt.get('template_id') != template_id
                    or receipt.get('revision') != revision
                    or receipt.get('sql') != _sql(template_id)
                    or not receipt.get('targets')):
                raise RemediationConflictError('UNVALIDATED_REPAIR')
            candidate = _candidate(conn, incident, template_id, validator_fn or _default_validator)
            if (not candidate['valid_for_approval']
                    or candidate['targets'] != receipt['targets']
                    or candidate['table_diffs'] != receipt.get('table_diffs')):
                raise RemediationConflictError('POST_CHECK_FAILED')
            for key in ('total_orders', 'total_gmv_cents', 'active_customers', 'avg_order_value_cents'):
                if candidate['after']['exec_finance_kpi'].get(key) != receipt['after']['exec_finance_kpi'].get(key):
                    raise RemediationConflictError('POST_CHECK_FAILED')
            revision += 1
            conn.execute("UPDATE pipeline_meta SET value = ? WHERE key = 'data_revision'", (str(revision),))
            summary = _LABELS[template_id] + ' applied and rechecked.'
            if template_id == 'quarantine_missing_source_batch':
                summary = 'Missing delivery quarantined. Revenue remains incomplete until source replay.'
            conn.execute('''UPDATE incidents SET status = 'resolved', resolved_revision = ?,
                updated_at = ?, resolution_summary = ? WHERE incident_id = ?''',
                (revision, _now(), summary, incident_id))
            _increment(conn, 'incidents_resolved')
            _audit(conn, incident_id, revision, 'repair_applied', summary,
                   {'template_id': template_id, 'validated_revision': expected_revision,
                    'targets': candidate['targets'], 'post_checks': candidate['post_checks']})
    except RemediationConflictError as exc:
        counters = {'DUPLICATE_APPROVAL': 'duplicate_approvals_refused',
                    'STALE_REVISION': 'stale_approvals_refused',
                    'POST_CHECK_FAILED': 'false_repairs_blocked'}
        if exc.code in counters:
            _record_counter(conn, counters[exc.code])
        raise
    return {'incident_id': incident_id, 'template_id': template_id, 'revision': revision,
            'status': 'resolved', 'resolution_summary': summary,
            'post_checks': candidate['post_checks'], 'after': candidate['after']}
