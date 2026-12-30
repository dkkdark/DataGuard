"""Persistent orders pipeline and transactional storage operations."""

import csv
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


class CSVValidationError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__('CSV validation failed')


_FIELDS = ('order_id', 'customer_id', 'sku', 'quantity', 'unit_price_cents',
           'currency', 'status', 'created_at')
_METRICS = ('faults_injected', 'monitoring_runs', 'incidents_opened',
            'incidents_resolved', 'dry_runs_executed', 'false_repairs_blocked',
            'stale_approvals_refused', 'duplicate_approvals_refused',
            'rejected_inputs', 'csv_rows_ingested')
_FAULTS = ('schema_drift', 'duplicate_ids', 'missing_batch', 'unusual_revenue')
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS pipeline_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS historical_runs (
    run_id TEXT PRIMARY KEY, run_ts TEXT, batch_id TEXT, row_count INT,
    gross_revenue_cents INT, avg_order_cents REAL, duplicate_count INT,
    null_violation_count INT, schema_drift_count INT,
    freshness_lag_minutes REAL, status TEXT
);
CREATE TABLE IF NOT EXISTS raw_orders_ingest (
    raw_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, order_id TEXT,
    legacy_price_usd TEXT, legacy_currency_code TEXT, payload_json TEXT,
    schema_version TEXT, ingested_at TEXT
);
CREATE TABLE IF NOT EXISTS expected_batches (
    batch_id TEXT PRIMARY KEY, expected_by TEXT, expected_min_rows INT,
    delivered_rows INT, source_status TEXT, resolution_state TEXT DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS stg_orders_validated (
    stg_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, order_id TEXT,
    customer_id TEXT, sku TEXT, quantity INT, unit_price_cents INT,
    currency TEXT, status TEXT, created_at TEXT, schema_valid INT DEFAULT 1,
    validation_note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS quarantined_orders (
    quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT, stg_id INT, batch_id TEXT,
    order_id TEXT, reason TEXT, row_snapshot_json TEXT, quarantined_at TEXT
);
CREATE TABLE IF NOT EXISTS mart_daily_revenue (
    day TEXT PRIMARY KEY, order_count INT, distinct_orders INT,
    gross_revenue_cents INT, avg_order_cents REAL,
    completeness_status TEXT DEFAULT 'complete'
);
CREATE TABLE IF NOT EXISTS mart_customer_ltv (
    customer_id TEXT PRIMARY KEY, order_count INT, lifetime_value_cents INT,
    last_order_at TEXT
);
CREATE TABLE IF NOT EXISTS exec_finance_kpi (
    kpi_id TEXT PRIMARY KEY, total_orders INT, total_gmv_cents INT,
    avg_order_value_cents REAL, active_customers INT, health_flag TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT,
    status TEXT, severity TEXT, fault_type TEXT, title TEXT,
    root_cause_node TEXT, impacted_nodes_json TEXT, detection_revision INT,
    resolved_revision INT, recommended_template_id TEXT, evidence_json TEXT,
    ml_diagnosis_json TEXT, dry_run_receipt_json TEXT, resolution_summary TEXT
);
CREATE TABLE IF NOT EXISTS check_results (
    check_run_id TEXT PRIMARY KEY, run_at TEXT, revision INT, check_name TEXT,
    category TEXT, target_node TEXT, status TEXT, observed_value TEXT,
    threshold_spec TEXT, details TEXT
);
CREATE TABLE IF NOT EXISTS audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, revision INT,
    event_type TEXT, actor TEXT, incident_id TEXT, summary TEXT, details_json TEXT
);
CREATE TABLE IF NOT EXISTS metrics_counters (
    metric_key TEXT PRIMARY KEY, metric_value INT
);
CREATE INDEX IF NOT EXISTS raw_batch_order ON raw_orders_ingest(batch_id, order_id);
CREATE INDEX IF NOT EXISTS staged_order ON stg_orders_validated(order_id);
CREATE INDEX IF NOT EXISTS staged_batch ON stg_orders_validated(batch_id);
CREATE INDEX IF NOT EXISTS incident_status ON incidents(status, fault_type);
'''


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _begin(conn):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')


def get_revision(conn):
    row = conn.execute('SELECT value FROM pipeline_meta WHERE key = ?',
                       ('data_revision',)).fetchone()
    if row is None:
        raise RuntimeError('Database has not been initialized')
    return int(row[0])


def bump_revision(conn):
    conn.execute('UPDATE pipeline_meta SET value = CAST(value AS INTEGER) + 1 '
                 'WHERE key = ?', ('data_revision',))
    return get_revision(conn)


def _count(conn, key, amount=1):
    conn.execute('UPDATE metrics_counters SET metric_value = metric_value + ? '
                 'WHERE metric_key = ?', (amount, key))


def _audit(conn, event_type, summary, details, actor='user'):
    conn.execute('INSERT INTO audit_events '
                 '(created_at, revision, event_type, actor, summary, details_json) '
                 'VALUES (?, ?, ?, ?, ?, ?)',
                 (_stamp(_now()), get_revision(conn), event_type, actor,
                  summary, _json(details)))


def init_db(db_path='data/dataguard.db'):
    path = Path(db_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA foreign_keys = ON')
        conn.executescript(_SCHEMA)
        with conn:
            _begin(conn)
            if conn.execute('SELECT 1 FROM pipeline_meta WHERE key = ?',
                            ('data_revision',)).fetchone() is None:
                existing = conn.execute('''
                    SELECT EXISTS(SELECT 1 FROM historical_runs)
                        OR EXISTS(SELECT 1 FROM raw_orders_ingest)
                        OR EXISTS(SELECT 1 FROM stg_orders_validated)
                        OR EXISTS(SELECT 1 FROM expected_batches)
                        OR EXISTS(SELECT 1 FROM quarantined_orders)
                        OR EXISTS(SELECT 1 FROM mart_daily_revenue)
                        OR EXISTS(SELECT 1 FROM mart_customer_ltv)
                        OR EXISTS(SELECT 1 FROM exec_finance_kpi)
                        OR EXISTS(SELECT 1 FROM incidents)
                        OR EXISTS(SELECT 1 FROM check_results)
                        OR EXISTS(SELECT 1 FROM audit_events)
                        OR EXISTS(SELECT 1 FROM metrics_counters)
                        OR EXISTS(SELECT 1 FROM pipeline_meta)
                ''').fetchone()[0]
                if existing:
                    raise RuntimeError('Existing pipeline has no revision metadata')
                conn.executemany('INSERT INTO pipeline_meta VALUES (?, ?)',
                                 [('data_revision', '1'), ('clock_offset_minutes', '0'),
                                  ('ollama_enabled', '0')])
                conn.executemany('INSERT INTO metrics_counters VALUES (?, ?)',
                                 [(key, 0) for key in _METRICS])
                _seed(conn)
                _audit(conn, 'pipeline_initialized', 'Seeded 150 orders in three batches',
                       {'orders': 150, 'batches': 3}, 'system')
        return conn
    except Exception:
        conn.close()
        raise


def _insert_batch(conn, batch_id, orders, ingested_at):
    count = len(orders)
    conn.execute('INSERT INTO expected_batches '
                 '(batch_id, expected_by, expected_min_rows, delivered_rows, source_status) '
                 'VALUES (?, ?, ?, ?, ?)',
                 (batch_id, ingested_at, count, count, 'delivered'))
    conn.executemany('INSERT INTO raw_orders_ingest '
                     '(batch_id, order_id, payload_json, schema_version, ingested_at) '
                     'VALUES (?, ?, ?, ?, ?)',
                     ((batch_id, order['order_id'], _json(order), 'v2', ingested_at)
                      for order in orders))
    conn.executemany('INSERT INTO stg_orders_validated '
                     '(batch_id, order_id, customer_id, sku, quantity, unit_price_cents, '
                     'currency, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     ((batch_id,) + tuple(order[key] for key in _FIELDS)
                      for order in orders))


def _seed(conn):
    now = _now()
    for batch in range(3):
        arrival = now - timedelta(days=2 - batch, minutes=5)
        orders = []
        for index in range(50):
            number = batch * 50 + index
            orders.append({
                'order_id': f'ORD-{10001 + number}',
                'customer_id': f'CUS-{1000 + (number * 17) % 83}',
                'sku': f'SKU-{101 + (number * 7) % 24}',
                'quantity': 1 + (number * 7) % 3,
                'unit_price_cents': 1250 + (number * 379) % 8500,
                'currency': 'USD', 'status': 'paid',
                'created_at': _stamp(arrival - timedelta(minutes=49 - index)),
            })
        _insert_batch(conn, f'BATCH-{batch + 1:03d}', orders, _stamp(arrival))
    rebuild_marts(conn)
    average = conn.execute('SELECT avg_order_value_cents FROM exec_finance_kpi').fetchone()[0]
    for index in range(16):
        count = 150 + (index * 7) % 13 - 6
        gross = round(count * average * (1 + ((index * 11) % 17 - 8) / 200))
        conn.execute('INSERT INTO historical_runs VALUES '
                     '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     (f'RUN-{index + 1:03d}', _stamp(now - timedelta(days=16 - index)),
                      f'HIST-{index + 1:03d}', count, gross, gross / count,
                      0, 0, 0, 3 + index % 8, 'healthy'))


def rebuild_marts(conn):
    """Recompute derived data inside the caller's transaction."""
    conn.execute('DELETE FROM mart_daily_revenue')
    conn.execute('DELETE FROM mart_customer_ltv')
    conn.execute('DELETE FROM exec_finance_kpi')
    incomplete = conn.execute('SELECT EXISTS(SELECT 1 FROM expected_batches '
                              'WHERE delivered_rows < expected_min_rows)').fetchone()[0]
    conn.execute('''
        INSERT INTO mart_daily_revenue
        SELECT substr(created_at, 1, 10), COUNT(*), COUNT(DISTINCT order_id),
               COALESCE(SUM(CASE WHEN currency = 'USD'
                                 THEN quantity * unit_price_cents ELSE 0 END), 0),
               COALESCE(AVG(CASE WHEN currency = 'USD'
                                 THEN quantity * unit_price_cents END), 0),
               CASE WHEN COUNT(unit_price_cents) < COUNT(*) OR EXISTS (
                   SELECT 1 FROM expected_batches eb
                   WHERE eb.delivered_rows < eb.expected_min_rows
                     AND substr(eb.expected_by, 1, 10) =
                         substr(stg_orders_validated.created_at, 1, 10)
               ) THEN 'incomplete' ELSE 'complete' END
        FROM stg_orders_validated GROUP BY substr(created_at, 1, 10)
    ''')
    # Represent absent delivery days without creating source orders.
    conn.execute('''
        INSERT INTO mart_daily_revenue
            (day, order_count, distinct_orders, gross_revenue_cents,
             avg_order_cents, completeness_status)
        SELECT DISTINCT substr(eb.expected_by, 1, 10), 0, 0, 0, 0, 'incomplete'
        FROM expected_batches eb
        WHERE eb.delivered_rows < eb.expected_min_rows
          AND eb.expected_by IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM mart_daily_revenue daily
              WHERE daily.day = substr(eb.expected_by, 1, 10)
          )
    ''')
    conn.execute('''
        INSERT INTO mart_customer_ltv
        SELECT customer_id, COUNT(*),
               COALESCE(SUM(CASE WHEN currency = 'USD'
                                 THEN quantity * unit_price_cents ELSE 0 END), 0),
               MAX(created_at)
        FROM stg_orders_validated GROUP BY customer_id
    ''')
    conn.execute('''
        INSERT INTO exec_finance_kpi
        SELECT ?, COUNT(*),
               COALESCE(SUM(CASE WHEN currency = 'USD'
                                 THEN quantity * unit_price_cents ELSE 0 END), 0),
               COALESCE(AVG(CASE WHEN currency = 'USD'
                                 THEN quantity * unit_price_cents END), 0),
               COUNT(DISTINCT customer_id),
               CASE WHEN ? THEN 'incomplete'
                    WHEN COUNT(*) != COUNT(DISTINCT order_id)
                      OR COUNT(unit_price_cents) != COUNT(*)
                      OR MIN(unit_price_cents) < 1 OR MAX(unit_price_cents) > 500000
                      OR MIN(schema_valid) = 0 THEN 'degraded'
                    ELSE 'healthy' END, ?
        FROM stg_orders_validated
    ''', ('finance', incomplete, _stamp(_now())))


def _available_batch_id(conn, prefix):
    number = get_revision(conn) + 1
    while True:
        candidate = f'{prefix}-{number:06d}'
        if conn.execute('SELECT 1 FROM expected_batches WHERE batch_id = ?',
                        (candidate,)).fetchone() is None:
            return candidate
        number += 1


def _drift(conn):
    rows = conn.execute('''
        SELECT s.batch_id, s.order_id, s.unit_price_cents, r.payload_json
        FROM stg_orders_validated s JOIN raw_orders_ingest r
          ON r.batch_id = s.batch_id AND r.order_id = s.order_id
        WHERE s.schema_valid = 1 AND s.currency = 'USD'
          AND s.unit_price_cents BETWEEN 1 AND 500000
        GROUP BY s.batch_id, s.order_id HAVING COUNT(*) = 1
        ORDER BY s.stg_id DESC LIMIT 8
    ''').fetchall()
    if not rows:
        raise ValueError('No eligible USD orders for schema drift')
    for batch, order, cents, payload in rows:
        legacy = f'{cents // 100}.{cents % 100:02d}'
        source = json.loads(payload or '{}')
        source.pop('unit_price_cents', None)
        source.pop('currency', None)
        source.update(legacy_price_usd=legacy, legacy_currency_code='USD')
        conn.execute('UPDATE raw_orders_ingest SET legacy_price_usd = ?, '
                     'legacy_currency_code = ?, payload_json = ?, schema_version = ? '
                     'WHERE batch_id = ? AND order_id = ?',
                     (legacy, 'USD', _json(source), 'v1', batch, order))
        conn.execute('UPDATE stg_orders_validated SET unit_price_cents = NULL, '
                     'schema_valid = ?, validation_note = ? '
                     'WHERE batch_id = ? AND order_id = ?',
                     (0, 'Legacy price field requires normalization', batch, order))
    return {'order_ids': [row[1] for row in rows]}


def inject_fault(conn, fault_type):
    if fault_type not in _FAULTS:
        raise ValueError('Unknown pipeline fault')
    with conn:
        _begin(conn)
        if fault_type == 'schema_drift':
            details = _drift(conn)
        elif fault_type == 'duplicate_ids':
            cursor = conn.execute('''
                INSERT INTO stg_orders_validated
                    (batch_id, order_id, customer_id, sku, quantity, unit_price_cents,
                     currency, status, created_at, schema_valid, validation_note)
                SELECT batch_id, order_id, customer_id, sku, quantity, unit_price_cents,
                       currency, status, created_at, schema_valid, ?
                FROM stg_orders_validated
                WHERE schema_valid = 1 AND unit_price_cents BETWEEN 1 AND 500000
                ORDER BY stg_id ASC LIMIT 5
            ''', ('Replayed staging delivery',))
            if not cursor.rowcount:
                raise ValueError('No eligible orders to replay')
            details = {'replayed_rows': cursor.rowcount}
        elif fault_type == 'missing_batch':
            batch = _available_batch_id(conn, 'MISSING')
            due = _stamp(_now() - timedelta(minutes=30))
            conn.execute('INSERT INTO expected_batches VALUES (?, ?, ?, ?, ?, ?)',
                         (batch, due, 50, 0, 'missing', 'open'))
            details = {'batch_id': batch, 'expected_min_rows': 50, 'delivered_rows': 0}
        else:
            row = conn.execute('''
                SELECT stg_id, order_id, unit_price_cents FROM stg_orders_validated
                WHERE schema_valid = 1 AND currency = 'USD'
                  AND unit_price_cents BETWEEN 1 AND 500000
                ORDER BY quantity DESC, stg_id ASC LIMIT 1
            ''').fetchone()
            if row is None:
                raise ValueError('No eligible USD order for revenue anomaly')
            price = 9999900
            conn.execute('UPDATE stg_orders_validated SET unit_price_cents = ?, '
                         'validation_note = ? WHERE stg_id = ?',
                         (price, 'Unexpected price scale during transformation', row[0]))
            details = {'order_id': row[1], 'previous_price_cents': row[2],
                       'unit_price_cents': price}
        rebuild_marts(conn)
        revision = bump_revision(conn)
        _count(conn, 'faults_injected')
        details['fault_type'] = fault_type
        _audit(conn, 'fault_injected', 'Injected ' + fault_type.replace('_', ' '), details)
    return {'revision': revision, **details}


def _error(row, message):
    return {'row': row, 'message': message}


def _formula_like(value):
    prefixes = ('=', '+', '-', '@', '\t', '\r')
    return value.startswith(prefixes) or value.strip().startswith(prefixes)


def _parse_csv(text):
    if not isinstance(text, str):
        raise CSVValidationError([_error(1, 'Expected CSV text')])
    try:
        size = len(text.encode('utf-8'))
    except UnicodeEncodeError as exc:
        raise CSVValidationError([_error(1, 'CSV must be valid UTF-8')]) from exc
    if size > 512 * 1024:
        raise CSVValidationError([_error(1, 'CSV exceeds 512 KB')])
    reader = csv.reader(io.StringIO(text.removeprefix('\ufeff'), newline=''), strict=True)
    errors = []
    orders = []
    seen = set()
    try:
        headers = next(reader, [])
        if any(_formula_like(name) for name in headers):
            raise CSVValidationError([_error(1, 'Formula-like column names are forbidden')])
        missing = [field for field in _FIELDS if field not in headers]
        if missing:
            raise CSVValidationError([_error(1, 'Missing columns: ' + ', '.join(missing))])
        if len(set(headers)) != len(headers) or any(not name.strip() for name in headers):
            raise CSVValidationError([_error(1, 'Column names must be unique and nonempty')])
        for index, values in enumerate(reader, 1):
            line = reader.line_num
            if index > 2000:
                raise CSVValidationError([_error(line, 'CSV exceeds 2000 orders')])
            if len(values) != len(headers):
                errors.append(_error(line, 'Column count does not match the header'))
                continue
            unsafe = [name for name, value in zip(headers, values)
                      if _formula_like(value)]
            if unsafe:
                errors.append(_error(line, 'Formula-like value in ' + ', '.join(unsafe)))
                continue
            source = dict(zip(headers, values))
            order = {field: source[field].strip() for field in _FIELDS}
            problems = []
            for field, value in order.items():
                if not value or '\x00' in value:
                    problems.append(field + ' must contain a valid value')
            for field, maximum in (('quantity', 1000), ('unit_price_cents', 500000)):
                value = order[field]
                digits = value.lstrip('0') or '0'
                if (not value.isascii() or not value.isdecimal() or len(digits) > 6
                        or not 1 <= int(digits) <= maximum):
                    problems.append(f'{field} must be an integer from 1 to {maximum}')
                else:
                    order[field] = int(digits)
            if order['currency'] not in ('USD', 'EUR', 'GBP'):
                problems.append('currency must be USD, EUR or GBP')
            try:
                value = order['created_at']
                if value.endswith('Z'):
                    value = value[:-1] + '+00:00'
                created = datetime.fromisoformat(value)
                if created.tzinfo is None:
                    raise ValueError('Missing timezone')
                order['created_at'] = _stamp(created)
            except (ValueError, OverflowError):
                problems.append('created_at must be an ISO 8601 timestamp with timezone')
            if order['order_id'] in seen:
                problems.append('Duplicate order_id in CSV')
            seen.add(order['order_id'])
            if problems:
                errors.append(_error(line, '; '.join(problems)))
            else:
                orders.append((line, order))
    except csv.Error as exc:
        errors.append(_error(max(reader.line_num, 1), 'Malformed CSV: ' + str(exc)))
    if errors:
        raise CSVValidationError(errors)
    if not orders:
        raise CSVValidationError([_error(2, 'CSV must contain at least one order')])
    return orders


def ingest_orders_csv(conn, csv_text, batch_id=None):
    try:
        with conn:
            _begin(conn)
            parsed = _parse_csv(csv_text)
            if batch_id is None:
                batch_id = _available_batch_id(conn, 'CSV')
            if (not isinstance(batch_id, str) or not batch_id.strip()
                    or '\x00' in batch_id or _formula_like(batch_id)):
                raise CSVValidationError([_error(1, 'Invalid or formula-like batch_id')])
            batch_id = batch_id.strip()
            if conn.execute('SELECT 1 FROM expected_batches WHERE batch_id = ?',
                            (batch_id,)).fetchone():
                raise CSVValidationError([_error(1, 'Batch already exists')])
            errors = []
            for line, order in parsed:
                if conn.execute('SELECT 1 FROM stg_orders_validated WHERE order_id = ? '
                                'UNION ALL SELECT 1 FROM raw_orders_ingest '
                                'WHERE order_id = ? LIMIT 1',
                                (order['order_id'], order['order_id'])).fetchone():
                    errors.append(_error(line, 'order_id already exists'))
            if errors:
                raise CSVValidationError(errors)
            orders = [order for _, order in parsed]
            _insert_batch(conn, batch_id, orders, _stamp(_now()))
            rebuild_marts(conn)
            revision = bump_revision(conn)
            _count(conn, 'csv_rows_ingested', len(orders))
            _audit(conn, 'csv_ingested', f'Imported {len(orders)} orders',
                   {'batch_id': batch_id, 'rows': len(orders)})
    except CSVValidationError:
        # The failed transaction has rolled back before counting the rejection.
        with conn:
            _begin(conn)
            _count(conn, 'rejected_inputs')
        raise
    return {'revision': revision, 'batch_id': batch_id, 'rows_ingested': len(orders)}


def set_runtime_options(conn, clock_offset_minutes=None, ollama_enabled=None):
    if clock_offset_minutes is not None and type(clock_offset_minutes) is not int:
        raise ValueError('clock_offset_minutes must be an integer')
    if ollama_enabled is not None and type(ollama_enabled) is not bool:
        raise ValueError('ollama_enabled must be a boolean')
    updates = {}
    if clock_offset_minutes is not None:
        updates['clock_offset_minutes'] = str(clock_offset_minutes)
    if ollama_enabled is not None:
        updates['ollama_enabled'] = str(int(ollama_enabled))
    with conn:
        _begin(conn)
        changed = {}
        for key, value in updates.items():
            cursor = conn.execute('UPDATE pipeline_meta SET value = ? '
                                  'WHERE key = ? AND value != ?', (value, key, value))
            if cursor.rowcount:
                changed[key] = value
        if changed:
            bump_revision(conn)
            _audit(conn, 'runtime_options_changed', 'Updated monitoring settings', changed)
        revision = get_revision(conn)
    return revision


def reset_pipeline(conn):
    with conn:
        _begin(conn)
        revision = bump_revision(conn)
        conn.execute('DELETE FROM historical_runs')
        conn.execute('DELETE FROM raw_orders_ingest')
        conn.execute('DELETE FROM expected_batches')
        conn.execute('DELETE FROM stg_orders_validated')
        conn.execute('DELETE FROM quarantined_orders')
        conn.execute('DELETE FROM check_results')
        conn.execute('UPDATE pipeline_meta SET value = ? WHERE key IN (?, ?)',
                     ('0', 'clock_offset_minutes', 'ollama_enabled'))
        # Preserve evidence without counting a reset as a verified recovery.
        conn.execute('UPDATE incidents SET status = ?, updated_at = ?, '
                     'resolved_revision = ?, resolution_summary = ? '
                     'WHERE status NOT IN (?, ?)',
                     ('resolved', _stamp(_now()), revision,
                      'Closed by pipeline reset without an approved repair',
                      'resolved', 'closed'))
        _seed(conn)
        _audit(conn, 'pipeline_reset', 'Restored healthy seed data and default settings',
               {'orders': 150, 'batches': 3})
    return revision


_QUERIES = {
    'historical_runs': 'SELECT * FROM historical_runs ORDER BY run_ts, run_id',
    'raw_orders_ingest': 'SELECT * FROM raw_orders_ingest ORDER BY raw_id',
    'expected_batches': 'SELECT * FROM expected_batches ORDER BY expected_by, batch_id',
    'stg_orders_validated': 'SELECT * FROM stg_orders_validated ORDER BY stg_id',
    'quarantined_orders': 'SELECT * FROM quarantined_orders ORDER BY quarantine_id DESC',
    'mart_daily_revenue': 'SELECT * FROM mart_daily_revenue ORDER BY day',
    'mart_customer_ltv': 'SELECT * FROM mart_customer_ltv ORDER BY customer_id',
    'incidents': 'SELECT * FROM incidents ORDER BY created_at DESC, rowid DESC',
    'check_results': 'SELECT * FROM check_results ORDER BY run_at DESC, rowid DESC',
    'audit_events': 'SELECT * FROM audit_events ORDER BY event_id DESC',
}


def _records(conn, query):
    cursor = conn.execute(query)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def get_pipeline_snapshot(conn):
    # A caller may already be validating an uncommitted repair.
    owns_read = not conn.in_transaction
    if owns_read:
        conn.execute('BEGIN')
    try:
        meta = dict(conn.execute('SELECT key, value FROM pipeline_meta'))
        snapshot = {name: _records(conn, query) for name, query in _QUERIES.items()}
        snapshot['revision'] = int(meta['data_revision'])
        snapshot['meta'] = {
            'clock_offset_minutes': int(meta['clock_offset_minutes']),
            'ollama_enabled': meta['ollama_enabled'] == '1',
        }
        kpis = _records(conn, 'SELECT * FROM exec_finance_kpi ORDER BY kpi_id LIMIT 1')
        snapshot['exec_finance_kpi'] = kpis[0] if kpis else {}
        snapshot['metrics'] = dict(conn.execute(
            'SELECT metric_key, metric_value FROM metrics_counters'))
        for incident in snapshot['incidents']:
            for key, default in (('impacted_nodes', []), ('evidence', {}),
                                 ('ml_diagnosis', {}), ('dry_run_receipt', None)):
                encoded = incident.get(key + '_json')
                incident[key] = json.loads(encoded) if encoded else default
        for event in snapshot['audit_events']:
            event['details'] = json.loads(event['details_json'] or '{}')
        return snapshot
    finally:
        if owns_read:
            conn.rollback()
