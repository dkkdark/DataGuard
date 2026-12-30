"""Read-only pipeline evaluation and transactional monitoring history."""

import http.client
import json
import socket
import statistics
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .ml_benchmark import diagnose_features


RAW = 'raw_orders_ingest'
STAGE = 'stg_orders_validated'
DAILY = 'mart_daily_revenue'
LTV = 'mart_customer_ltv'
KPI = 'exec_finance_kpi'
DAG_EDGES = ((RAW, STAGE), (STAGE, DAILY), (STAGE, LTV), (DAILY, KPI), (LTV, KPI))
LABELS = {RAW: 'Raw orders', STAGE: 'Validated orders', DAILY: 'Daily revenue',
          LTV: 'Customer LTV', KPI: 'Finance KPI'}
FAULTS = {
    'schema_drift': (RAW, 'Order schema drift', 'normalize_schema_drift_v2'),
    'duplicate_ids': (STAGE, 'Duplicate order IDs', 'deduplicate_staging_orders'),
    'invalid_quantity': (STAGE, 'Invalid order quantities', None),
    'missing_batch': (RAW, 'Incomplete source delivery', 'quarantine_missing_source_batch'),
    'unusual_revenue': (STAGE, 'Invalid order prices', 'quarantine_revenue_outliers'),
    'freshness': (RAW, 'Order ingestion is overdue', None),
    'revenue_anomaly': (STAGE, 'Revenue outside historical range', None),
}
DEFAULT_ENDPOINT = 'http://127.0.0.1:11434/api/generate'


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError('Expected an ISO 8601 timestamp with timezone')
    return value.astimezone(timezone.utc)


def _downstream(root):
    reached = {root}
    pending = [root]
    while pending:
        current = pending.pop()
        for source, target in DAG_EDGES:
            if source == current and target not in reached:
                reached.add(target)
                pending.append(target)
    return [node for node in LABELS if node in reached and node != root]


def _lineage(incidents):
    roots = {item['root_cause_node'] for item in incidents}
    impacted = {node for item in incidents for node in item['impacted_nodes']}
    nodes = []
    for node, label in LABELS.items():
        status = 'root-cause' if node in roots else 'impacted' if node in impacted else 'healthy'
        nodes.append({'id': node, 'label': label, 'status': status})
    return {'nodes': nodes, 'edges': [{'from': source, 'to': target}
                                     for source, target in DAG_EDGES]}


def _interrupt_request(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        # The response may already have closed the socket.
        pass


def _local_summary(endpoint, summary):
    parsed = urlsplit(endpoint)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1')
            or parsed.username is not None or parsed.password is not None
            or parsed.path != '/api/generate' or parsed.query or parsed.fragment):
        raise ValueError('Ollama requires a literal loopback HTTP endpoint')
    host = parsed.hostname
    port = parsed.port if parsed.port is not None else 80
    if not port:
        raise ValueError('Invalid Ollama port')
    body = json.dumps({'model': 'llama3.2', 'stream': False,
                       'prompt': 'Summarize these verified monitoring findings in two sentences. Do not propose SQL. ' + summary,
                       'options': {'temperature': 0, 'num_predict': 96}}).encode()
    # Direct HTTP avoids proxies and redirects. A socket timeout alone allows trickle reads.
    deadline = time.monotonic() + 1.5
    connection = http.client.HTTPConnection(host, port, timeout=1.5)
    try:
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Ollama connection deadline exceeded')
        timer = threading.Timer(remaining, _interrupt_request, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            connection.request('POST', '/api/generate', body=body,
                               headers={'Content-Type': 'application/json', 'Connection': 'close'})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError('Unexpected Ollama response status')
                content = response.read(65537)
        finally:
            timer.cancel()
            timer.join()
    finally:
        connection.close()
    if time.monotonic() >= deadline:
        raise TimeoutError('Ollama response deadline exceeded')
    if len(content) > 65536:
        raise ValueError('Ollama response exceeds 64 KiB')
    payload = json.loads(content)
    text = payload.get('response') if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Empty Ollama response')
    return text.strip()[:2000]


def _reporting_incomplete(snapshot):
    kpi = snapshot.get(KPI) or {}
    return kpi.get('health_flag') == 'incomplete' or any(
        batch.get('resolution_state') == 'quarantined_missing_source'
        for batch in snapshot['expected_batches'])


def _narrative(incidents, enabled, endpoint, incomplete):
    summary = 'All monitored checks passed.' if not incidents else ' '.join(
        f"{item['title']} at {item['root_cause_node']}." for item in incidents)
    warning = 'Revenue reporting remains incomplete until the missing source data is replayed.'
    if incomplete:
        summary += ' ' + warning
    result = {'mode': 'offline_deterministic', 'text': summary, 'degraded_reason': ''}
    if not enabled:
        return result
    started = time.monotonic()
    try:
        text = _local_summary(endpoint, summary)
        # Keep verified completeness visible even if the model omits it.
        if incomplete and warning not in text:
            text = warning + ' ' + text
        return {'mode': 'ollama', 'text': text, 'degraded_reason': ''}
    except (TimeoutError, socket.timeout):
        reason = 'timed out after 1.5 seconds'
    except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError, AttributeError):
        reason = ('timed out after 1.5 seconds' if time.monotonic() - started >= 1.5
                  else 'is unavailable or returned an invalid response')
    result.update(mode='degraded_fallback', degraded_reason=f'Local Ollama {reason}. Showing offline findings.')
    return result


def _statistics(history, current):
    baseline = [float(row['avg_order_cents']) for row in history
                if row.get('status') in ('healthy', 'pass', 'success')
                and row.get('avg_order_cents') is not None]
    if len(baseline) < 3 or current is None:
        return None
    mean = statistics.fmean(baseline)
    median = statistics.median(baseline)
    deviation = statistics.pstdev(baseline)
    mad = statistics.median(abs(value - median) for value in baseline)
    # One cent is the smallest measurable nonzero dispersion.
    return {'baseline_count': len(baseline), 'mean_cents': mean, 'median_cents': median,
            'stddev_cents': deviation, 'mad_cents': mad, 'current_cents': current,
            'z_score': (current - mean) / max(deviation, 1.0),
            'mad_score': (current - median) / max(1.4826 * mad, 1.0)}


def evaluate_snapshot(snapshot, as_of=None, ollama_endpoint=DEFAULT_ENDPOINT):
    meta = snapshot.get('meta', {})
    now = datetime.now(timezone.utc) if as_of is None else _utc(as_of)
    now += timedelta(minutes=int(meta.get('clock_offset_minutes', 0)))
    raw = snapshot[RAW]
    staged = snapshot[STAGE]
    invalid = [row for row in staged if not row.get('schema_valid', 1)
               or row.get('unit_price_cents') is None]
    bad_quantities = [row for row in staged
                      if type(row.get('quantity')) is not int or not 1 <= row['quantity'] <= 1000]
    ids = Counter(row['order_id'] for row in staged)
    duplicates = [row for row in staged if ids[row['order_id']] > 1]
    extra = sum(count - 1 for count in ids.values())
    missing = [row for row in snapshot['expected_batches']
               if row.get('resolution_state', 'open') == 'open'
               and _utc(row['expected_by']) <= now
               and row['delivered_rows'] < row['expected_min_rows']]
    outliers = [row for row in staged if row.get('unit_price_cents') is not None
                and not 0 <= row['unit_price_cents'] <= 500000]
    latest = max((_utc(row['ingested_at']) for row in raw if row.get('ingested_at')), default=None)
    lag = max(0.0, (now - latest).total_seconds() / 60) if latest else None
    stale = lag is None or lag > 120
    kpi = snapshot.get(KPI) or {}
    current = kpi.get('avg_order_value_cents') if kpi.get('total_orders') else None
    stats = _statistics(snapshot['historical_runs'], current)
    checks = []

    def check(name, category, target, observed, threshold, failed, details):
        checks.append({'check_name': name, 'category': category, 'target_node': target,
                       'observed_value': str(observed), 'threshold_spec': threshold,
                       'status': 'fail' if failed else 'pass', 'details': details})

    check('schema_drift', 'contract', RAW, len(invalid), '0 invalid rows', bool(invalid),
          'Validated orders require a unit price in cents and a valid schema.')
    check('quantity_positive', 'contract', STAGE, len(bad_quantities), 'integer from 1 to 1000 inclusive',
          bool(bad_quantities), 'Count of missing, non-integer or out-of-range order quantities.')
    check('duplicate_ids', 'uniqueness', STAGE, extra, '0 repeated IDs', bool(extra),
          'Each order ID must occur once across staging.')
    check('missing_batch', 'completeness', RAW, len(missing), '0 overdue incomplete batches',
          bool(missing), 'Only open deliveries past their expected time are evaluated.')
    check('unit_price_bounds', 'contract', STAGE, len(outliers), '0–500000 cents',
          bool(outliers), 'Count of prices outside the inclusive permitted range.')
    check('freshness', 'freshness', RAW, round(lag, 3) if lag is not None else 'No ingestion',
          'at most 120 minutes', stale, 'Minutes since the most recent source ingestion.')
    anomalous = False
    for name, key, limit in [('revenue_z_score', 'z_score', 3.0), ('revenue_mad', 'mad_score', 3.5)]:
        score = stats[key] if stats else None
        failed = score is not None and abs(score) > limit
        anomalous = anomalous or failed
        details = ('Average order value against healthy historical runs. ' + json.dumps(stats)
                   if stats else 'Insufficient comparable orders or healthy history for scoring.')
        check(name, 'statistical', KPI, round(score, 4) if score is not None else 'Unavailable',
              f'absolute score <= {limit}', failed, details)

    count = max(1, len(staged))
    features = {'invalid_schema_fraction': len(invalid) / count,
                'duplicate_fraction': extra / count,
                'missing_fraction': len(missing) / max(1, len(snapshot['expected_batches'])),
                'outlier_fraction': len(outliers) / count,
                'freshness_minutes': lag if lag is not None else 480,
                'revenue_deviation': min(15, abs(stats['mad_score'])) if stats else 0}
    incidents = []

    def finding(fault, rows, evidence, repairable=True, sample_rows=None):
        root, title, template = FAULTS[fault]
        samples = rows if sample_rows is None else sample_rows
        evidence = dict(evidence, sample_rows=samples[:8], affected_count=len(rows))
        if template is not None:
            # Repair scope always comes from the complete affected population.
            batches = {row.get('batch_id') for row in rows}
            batch_id = next(iter(batches)) if len(batches) == 1 else None
            order_ids = []
            if fault != 'missing_batch':
                order_ids = list(dict.fromkeys(row.get('order_id') for row in rows))
            evidence.update(batch_id=batch_id, order_ids=order_ids)
            if not isinstance(batch_id, str) or not batch_id.strip():
                repairable = False
                evidence['blocked_reason'] = 'Repair requires one identifiable affected batch.'
            elif any(not isinstance(value, str) or not value.strip() for value in order_ids):
                repairable = False
                evidence['blocked_reason'] = 'Every affected order requires an identifiable order ID.'
        incidents.append({'fault_type': fault, 'title': title, 'status': 'open',
                          'severity': 'warning' if fault in ('freshness', 'revenue_anomaly') else 'critical',
                          'root_cause_node': root, 'impacted_nodes': _downstream(root),
                          'recommended_template_id': template if repairable else None,
                          'evidence': evidence, 'ml_diagnosis': diagnose_features(features)})

    if invalid:
        keys = {(row['batch_id'], row['order_id']) for row in invalid}
        sources = [row for row in raw if (row['batch_id'], row['order_id']) in keys]
        legacy = {(row['batch_id'], row['order_id']) for row in sources
                  if row.get('legacy_price_usd') is not None}
        finding('schema_drift', invalid, {'staged_rows': invalid[:8],
                'required_field': 'unit_price_cents', 'legacy_field': 'legacy_price_usd'},
                repairable=keys <= legacy, sample_rows=sources or invalid)
    if bad_quantities:
        finding('invalid_quantity', bad_quantities, {
            'required_field': 'quantity', 'minimum': 1, 'maximum': 1000, 'required_type': 'integer',
            'guidance': 'Verify quantities against the source orders and replay corrected records.'})
    if extra:
        finding('duplicate_ids', duplicates, {'extra_rows': extra})
    if missing:
        finding('missing_batch', missing, {'missing_rows': sum(
            row['expected_min_rows'] - row['delivered_rows'] for row in missing),
            'completeness': 'incomplete', 'guidance': 'Request source replay. Quarantine cannot replace missing orders.'},
            all(row['delivered_rows'] == 0 for row in missing))
    if outliers:
        finding('unusual_revenue', outliers, {'valid_range_cents': [0, 500000], 'statistics': stats})
    if stale:
        finding('freshness', [row for row in raw if row.get('ingested_at') and _utc(row['ingested_at']) == latest],
                {'latest_ingestion': latest.isoformat() if latest else None,
                 'lag_minutes': lag, 'sla_minutes': 120, 'evaluated_at': now.isoformat()})
    if anomalous and not (invalid or bad_quantities or extra or outliers or missing):
        ranked = sorted((row for row in staged if row.get('currency') == 'USD'),
                        key=lambda row: abs(row['quantity'] * row['unit_price_cents'] - stats['median_cents']),
                        reverse=True)
        finding('revenue_anomaly', ranked[:8], {'statistics': stats,
                'guidance': 'Review the largest deviations. Statistical drift alone does not authorize a repair.'})
    return {'healthy': not any(c['status'] == 'fail' for c in checks),
            'evaluated_at': now.isoformat(), 'checks': checks, 'lineage': _lineage(incidents),
            'detected_incidents': incidents,
            'narrative': _narrative(incidents, meta.get('ollama_enabled') in (True, '1'),
                                    ollama_endpoint, _reporting_incomplete(snapshot))}


def _snapshot(conn):
    # Read only monitoring inputs, including uncommitted changes on this connection.
    meta = dict(conn.execute('SELECT key, value FROM pipeline_meta'))
    data = {'revision': int(meta['data_revision']), 'meta': meta}
    for table in (RAW, STAGE, 'expected_batches', 'historical_runs', KPI):
        cursor = conn.execute('SELECT * FROM ' + table)
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, row)) for row in cursor]
        data[table] = (rows[0] if rows else {}) if table == KPI else rows
    return data


def _count(conn, key, amount=1):
    conn.execute('INSERT INTO metrics_counters(metric_key, metric_value) VALUES (?, ?) '
                 'ON CONFLICT(metric_key) DO UPDATE SET metric_value = metric_value + excluded.metric_value',
                 (key, amount))


def _persist(conn, result, revision):
    timestamp = result['evaluated_at']
    run_id = uuid.uuid4().hex
    for check in result['checks']:
        conn.execute('''INSERT INTO check_results
            (check_run_id, run_at, revision, check_name, category, target_node,
             status, observed_value, threshold_spec, details)
            VALUES (:check_run_id, :run_at, :revision, :check_name, :category, :target_node,
                    :status, :observed_value, :threshold_spec, :details)''',
                     dict(check, check_run_id=run_id + '-' + check['check_name'],
                          run_at=timestamp, revision=revision))
    active = {row[0]: row[1] for row in conn.execute(
        "SELECT fault_type, incident_id FROM incidents WHERE status = 'open' AND resolved_revision IS NULL")}
    opened = []
    for item in result['detected_incidents']:
        fault = item['fault_type']
        identifier = active.pop(fault, None)
        if identifier is None:
            identifier = 'INC-' + uuid.uuid4().hex
            opened.append(identifier)
        item['incident_id'] = identifier
        params = dict(item, timestamp=timestamp, revision=revision,
                      impacted=json.dumps(item['impacted_nodes']),
                      evidence_json=json.dumps(item['evidence'], allow_nan=False),
                      diagnosis=json.dumps(item['ml_diagnosis'], allow_nan=False))
        conn.execute('''INSERT INTO incidents
            (incident_id, created_at, updated_at, status, severity, fault_type, title,
             root_cause_node, impacted_nodes_json, detection_revision, recommended_template_id,
             evidence_json, ml_diagnosis_json)
            VALUES (:incident_id, :timestamp, :timestamp, 'open', :severity, :fault_type, :title,
                    :root_cause_node, :impacted, :revision, :recommended_template_id,
                    :evidence_json, :diagnosis)
            ON CONFLICT(incident_id) DO UPDATE SET
                updated_at = excluded.updated_at, severity = excluded.severity,
                title = excluded.title, root_cause_node = excluded.root_cause_node,
                impacted_nodes_json = excluded.impacted_nodes_json,
                recommended_template_id = excluded.recommended_template_id,
                evidence_json = excluded.evidence_json, ml_diagnosis_json = excluded.ml_diagnosis_json,
                dry_run_receipt_json = CASE WHEN incidents.detection_revision = excluded.detection_revision
                    AND incidents.recommended_template_id IS excluded.recommended_template_id
                    THEN incidents.dry_run_receipt_json ELSE NULL END,
                detection_revision = excluded.detection_revision''', params)
    # A cleared observation is distinct from an approved SQL recovery.
    for identifier in active.values():
        conn.execute('''UPDATE incidents SET status='resolved', updated_at=?, resolved_revision=?,
                        resolution_summary='Cleared on monitoring recheck without an approved repair.'
                        WHERE incident_id=? AND status='open' ''', (timestamp, revision, identifier))
    _count(conn, 'monitoring_runs')
    _count(conn, 'incidents_opened', len(opened))
    details = {'check_run_id': run_id, 'opened': opened, 'cleared': list(active.values()),
               'failed_checks': [c['check_name'] for c in result['checks'] if c['status'] == 'fail']}
    summary = f"Monitoring completed with {len(details['failed_checks'])} failed checks and {len(opened)} new incidents."
    conn.execute('''INSERT INTO audit_events
        (created_at, revision, event_type, actor, incident_id, summary, details_json)
        VALUES (?, ?, 'monitoring_run', 'monitoring', ?, ?, ?)''',
                 (timestamp, revision, opened[0] if len(opened) == 1 else None,
                  summary, json.dumps(details)))


def run_monitoring_pass(conn, as_of=None, ollama_endpoint=DEFAULT_ENDPOINT):
    """Persist one coherent observation without committing a caller's transaction."""
    nested = conn.in_transaction
    conn.execute('SAVEPOINT monitoring_pass' if nested else 'BEGIN IMMEDIATE')
    try:
        snapshot = _snapshot(conn)
        enabled = snapshot['meta'].get('ollama_enabled') in (True, '1')
        snapshot['meta']['ollama_enabled'] = False
        result = evaluate_snapshot(snapshot, as_of=as_of, ollama_endpoint=ollama_endpoint)
        _persist(conn, result, snapshot['revision'])
        conn.execute('RELEASE monitoring_pass' if nested else 'COMMIT')
    except BaseException:
        if nested:
            conn.execute('ROLLBACK TO monitoring_pass')
            conn.execute('RELEASE monitoring_pass')
        elif conn.in_transaction:
            conn.rollback()
        raise
    if enabled:
        result['narrative'] = _narrative(result['detected_incidents'], True, ollama_endpoint,
                                         _reporting_incomplete(snapshot))
    return result
