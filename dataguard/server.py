"""Local HTTP boundary for the DataGuard console."""

import argparse
import csv
import io
import json
import logging
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import comparison, ml_benchmark, monitoring, remediation, storage


STATIC = Path(__file__).resolve().parent / 'static'
ASSETS = {
    '/': ('index.html', 'text/html'),
    '/styles.css': ('styles.css', 'text/css'),
    '/renderers.mjs': ('renderers.mjs', 'text/javascript'),
    '/app.mjs': ('app.mjs', 'text/javascript'),
}
FAVICON = b'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 44">
  <path fill="#5EEAD4" d="M20 1 38 8 20 17 2 8Z"/>
  <path fill="#14B8A6" d="M2 8 20 17 20 43 7 32 2 21Z"/>
  <path fill="#0D9488" d="M38 8 20 17 20 43 33 32 38 21Z"/>
  <path fill="#99F6E4" d="M2 8 13 13 7 32 2 21Z"/>
  <path fill="#115E59" d="M38 8 27 13 33 32 38 21Z"/>
  <path fill="none" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round"
        stroke-linejoin="round" d="m12 22 5 5 11-12"/>
</svg>'''
MAX_BODY = 1024 * 1024
MAX_BATCH_ID_BYTES = 128
MAX_CSV_NAME_BYTES = 128
MAX_CSV_HEADER_BYTES = 1024
MAX_CSV_ERROR_BYTES = 16 * 1024
MAX_CSV_ERRORS = 50
INCIDENT = re.compile(r'/api/incidents/([A-Za-z0-9_-]+)(?:/(dry-run|apply))?')
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
       "style-src-attr 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'; form-action 'self'")


class RequestError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def _invalid(message):
    return RequestError(400, 'INVALID_REQUEST', message)


def _csv_header_problem(text):
    # Storage includes column names in per-row formula diagnostics.
    if not isinstance(text, str):
        return None  # Storage reports the type error.
    reader = csv.reader(io.StringIO(text.removeprefix('\ufeff'), newline=''), strict=True)
    try:
        names = next(reader, [])
    except csv.Error:
        return 'Malformed CSV header. Check quoting and field lengths.'
    total = 0
    for position, name in enumerate(names, 1):
        size = len(name.encode('utf-8'))
        if size > MAX_CSV_NAME_BYTES:
            return f'Column {position} name exceeds {MAX_CSV_NAME_BYTES} UTF-8 bytes.'
        total += size + int(position > 1)
        if total > MAX_CSV_HEADER_BYTES:
            return f'CSV header exceeds {MAX_CSV_HEADER_BYTES} UTF-8 bytes. Remove unused columns.'
    return None


def _csv_diagnostics(errors):
    # Budget the escaped JSON representation, including non-ASCII names.
    remaining = MAX_CSV_ERROR_BYTES
    shown = []
    for error in errors[:MAX_CSV_ERRORS]:
        message = error['message']
        if len(message) > 256:
            message = message[:253] + '...'
        item = {'row': error['row'], 'message': message}
        size = len(json.dumps(item, separators=(',', ':'))) + 1
        if size > remaining:
            break
        shown.append(item)
        remaining -= size
    return shown, len(errors) - len(shown)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON member')
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError('Invalid JSON number')


@lru_cache(maxsize=1)
def _benchmark():
    return ml_benchmark.run_heldout_benchmark()


def _validator():
    # Compare both sides of a candidate at exactly the same instant.
    instant = datetime.now(timezone.utc)

    def validate(conn):
        snapshot = storage.get_pipeline_snapshot(conn)
        snapshot['meta']['ollama_enabled'] = False
        return monitoring.evaluate_snapshot(snapshot, as_of=instant)

    return validate


def _rebuild_reporting_marts(conn):
    # Use the same reporting population and SQL as sandbox and approved repairs.
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        params = {'now': datetime.now(timezone.utc).isoformat()}
        for statement in remediation._REBUILD:
            conn.execute(statement, params)


def _open_database(db_path):
    # Storage initializes a thread-affine connection. Share a separate handle.
    path = str(Path(db_path).expanduser())
    with closing(storage.init_db(path)) as initialized:
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        try:
            if path == ':memory:':
                initialized.backup(conn)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys = ON')
            return conn
        except BaseException:
            conn.close()
            raise


class DataGuardServer(ThreadingHTTPServer):
    """Serialize complete pipeline operations, including their monitoring passes."""

    daemon_threads = False
    request_queue_size = 32

    def __init__(self, server_address=('127.0.0.1', 8765),
                 db_path='data/dataguard.db', *,
                 ollama_endpoint=monitoring.DEFAULT_ENDPOINT):
        self.lock = threading.RLock()
        self.ollama_endpoint = ollama_endpoint
        self.conn = None
        self.observation = None
        super().__init__(server_address, DataGuardHandler)
        try:
            self.conn = _open_database(db_path)
            self.restore_monitoring()
        except BaseException:
            self.server_close()
            raise

    def server_close(self):
        super().server_close()
        with self.lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None

    def restore_monitoring(self):
        # Insertion order survives simulated clocks moving backwards.
        latest = self.conn.execute(
            'SELECT revision, run_at FROM check_results ORDER BY rowid DESC LIMIT 1'
        ).fetchone()
        revision = storage.get_revision(self.conn)
        if latest is None or latest['revision'] != revision:
            _rebuild_reporting_marts(self.conn)
            self.monitor()
            return

        snapshot = storage.get_pipeline_snapshot(self.conn)
        # run_at already includes the clock offset applied by monitoring.
        snapshot['meta']['clock_offset_minutes'] = 0
        evaluation = monitoring.evaluate_snapshot(
            snapshot, as_of=latest['run_at'], ollama_endpoint=self.ollama_endpoint)
        self.observation = (revision, evaluation)

    def monitor(self, as_of=None):
        self.observation = None
        result = monitoring.run_monitoring_pass(
            self.conn, as_of=as_of, ollama_endpoint=self.ollama_endpoint)
        self.observation = (storage.get_revision(self.conn), result)
        return result

    def state(self):
        if not self.observation or self.observation[0] != storage.get_revision(self.conn):
            self.restore_monitoring()
        snapshot = storage.get_pipeline_snapshot(self.conn)
        evaluation = self.observation[1]
        snapshot.update(lineage=evaluation['lineage'],
                        narrative=evaluation['narrative'],
                        healthy=evaluation['healthy'],
                        evaluated_at=evaluation['evaluated_at'],
                        templates=remediation.list_templates())
        # Simulated timestamps can run backwards. The latest inserted pass wins.
        latest = self.conn.execute(
            'SELECT check_run_id FROM check_results ORDER BY rowid DESC LIMIT 1'
        ).fetchone()
        if latest:
            prefix = latest[0].split('-', 1)[0] + '-'
            snapshot['check_results'].sort(
                key=lambda row: not row['check_run_id'].startswith(prefix))
        return snapshot

    def count_rejection(self):
        with self.conn:
            self.conn.execute("UPDATE metrics_counters SET metric_value = metric_value + 1 "
                              "WHERE metric_key = 'rejected_inputs'")

    def reject(self, message):
        self.count_rejection()
        raise _invalid(message)

    def fields(self, payload, required=(), optional=()):
        keys = set(payload)
        if not set(required) <= keys or keys - set(required) - set(optional):
            self.reject('Missing or unsupported request fields.')

    def runtime_options(self, payload):
        self.fields(payload, optional=('clock_offset_minutes', 'ollama_enabled', 'as_of'))
        offset = payload.get('clock_offset_minutes')
        enabled = payload.get('ollama_enabled')
        if 'clock_offset_minutes' in payload and type(offset) is not int:
            self.reject('Clock offset must be an integer number of minutes.')
        if 'ollama_enabled' in payload and type(enabled) is not bool:
            self.reject('Ollama preference must be a boolean.')
        as_of = payload.get('as_of')
        try:
            now = datetime.now(timezone.utc)
            if 'as_of' in payload:
                if not isinstance(as_of, str):
                    raise ValueError
                instant = datetime.fromisoformat(as_of.replace('Z', '+00:00'))
                if instant.tzinfo is None:
                    raise ValueError
                instant = instant.astimezone(timezone.utc)
            else:
                instant = now
            minutes = offset
            if minutes is None:
                minutes = int(self.conn.execute(
                    "SELECT value FROM pipeline_meta WHERE key='clock_offset_minutes'"
                ).fetchone()[0])
            delta = timedelta(minutes=minutes)
            # Validate before committing options, including future ordinary rechecks.
            _ = instant + delta, now + delta
        except (ValueError, OverflowError):
            self.reject('Use a timezone-aware ISO 8601 timestamp and a valid time offset.')
        revision = storage.set_runtime_options(self.conn, offset, enabled)
        return dict(self.monitor(as_of), revision=revision)

    def mutate(self, path, payload):
        conn = self.conn
        match = INCIDENT.fullmatch(path)
        if match and match[2]:
            identifier, action = match.groups()
            template = remediation.validate_template_request(payload, conn)
            if action == 'dry-run':
                self.fields(payload, ('template_id',))
                return remediation.dry_run_remediation(
                    conn, identifier, template, validator_fn=_validator())
            self.fields(payload, ('template_id', 'revision'))
            result = remediation.apply_remediation(
                conn, identifier, template, payload['revision'], validator_fn=_validator())
        elif path == '/api/pipeline/break':
            self.fields(payload, ('fault_type',))
            try:
                result = storage.inject_fault(conn, payload['fault_type'])
            except ValueError as exc:
                self.reject(str(exc))
        elif path == '/api/pipeline/reset':
            self.fields(payload)
            result = {'revision': storage.reset_pipeline(conn)}
        elif path == '/api/orders/csv':
            self.fields(payload, ('csv_text',), ('batch_id',))
            batch_id = payload.get('batch_id')
            # This identifier is repeated in every imported row and its indexes.
            if isinstance(batch_id, str) and len(batch_id.encode('utf-8')) > MAX_BATCH_ID_BYTES:
                self.count_rejection()
                raise storage.CSVValidationError([{
                    'row': 1,
                    'message': f'batch_id must not exceed {MAX_BATCH_ID_BYTES} UTF-8 bytes.',
                }])
            problem = _csv_header_problem(payload['csv_text'])
            if problem:
                self.count_rejection()
                raise storage.CSVValidationError([{'row': 1, 'message': problem}])
            result = storage.ingest_orders_csv(conn, payload['csv_text'], batch_id)
        elif path == '/api/monitor/run':
            return self.runtime_options(payload)
        else:
            raise RequestError(404, 'NOT_FOUND', 'Unknown operation.')

        # Approved repairs already rebuild these tables inside their transaction.
        if path in ('/api/pipeline/break', '/api/pipeline/reset', '/api/orders/csv'):
            _rebuild_reporting_marts(conn)
        observation = self.monitor()
        if path == '/api/pipeline/break':
            for incident in observation['detected_incidents']:
                if incident['fault_type'] == payload['fault_type']:
                    result['incident_id'] = incident['incident_id']
                    break
        result['narrative'] = observation['narrative']
        return result

    def read(self, path):
        if path == '/api/state':
            return self.state()
        match = INCIDENT.fullmatch(path)
        if match and not match[2]:
            snapshot = storage.get_pipeline_snapshot(self.conn)
            for incident in snapshot['incidents']:
                if incident['incident_id'] == match[1]:
                    return incident
            raise RequestError(404, 'INCIDENT_NOT_FOUND', 'Incident not found.')
        raise RequestError(404, 'NOT_FOUND', 'Resource not found.')


class DataGuardHandler(BaseHTTPRequestHandler):
    server_version = 'DataGuard'
    timeout = 10

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header('Content-Type', content_type + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', CSP)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, data):
        body = json.dumps(data, allow_nan=False, separators=(',', ':')).encode('utf-8')
        self._send(status, 'application/json', body)

    def _error(self, status, code, message, **extra):
        self._json(status, {'error': {'code': code, 'message': message}, **extra})

    def _check_origin(self):
        hosts = self.headers.get_all('Host', [])
        origins = self.headers.get_all('Origin', [])
        forbidden = RequestError(403, 'FORBIDDEN', 'Use the local DataGuard origin.')
        if len(hosts) != 1 or len(origins) > 1:
            raise forbidden
        if self.command == 'POST' and not origins:
            raise forbidden
        host = hosts[0].lower()
        try:
            parsed = urlsplit('http://' + host)
            hostname = parsed.hostname
            port = parsed.port if parsed.port is not None else 80
            if hostname not in ('127.0.0.1', 'localhost', '::1'):
                raise forbidden
            literal = '[::1]' if hostname == '::1' else hostname
            expected = literal if parsed.port is None else f'{literal}:{port}'
            if host != expected or port != self.server.server_port:
                raise forbidden
            if origins:
                origin = urlsplit(origins[0])
                if (origin.scheme != 'http' or origin.netloc.lower() != host
                        or origins[0].lower() != 'http://' + host):
                    raise forbidden
        except ValueError:
            raise forbidden from None
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise forbidden

    def _discard_oversized_body(self, size):
        # Let local clients finish sending without buffering rejected uploads.
        remaining = min(size, MAX_BODY * 2)
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(1.0)
            while remaining:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(previous_timeout)

    def _body(self):
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') is not None or len(lengths) != 1
                or not re.fullmatch(r'[0-9]+', lengths[0])):
            raise _invalid('A single Content-Length is required.')
        digits = lengths[0].lstrip('0') or '0'
        if len(digits) > 7 or int(digits) > MAX_BODY:
            if len(digits) <= 7 and not self.headers.get('Expect'):
                self._discard_oversized_body(int(digits))
            raise RequestError(413, 'BODY_TOO_LARGE', 'Request exceeds 1 MiB.')
        if (len(self.headers.get_all('Content-Type', [])) != 1
                or self.headers.get_content_type() != 'application/json'
                or self.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
            raise RequestError(415, 'UNSUPPORTED_MEDIA_TYPE', 'Send UTF-8 application/json.')
        size = int(digits)
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise _invalid('Incomplete request body.')
        try:
            payload = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant)
            if not isinstance(payload, dict):
                raise ValueError
            # Reject escaped lone surrogates and overflowing JSON numbers.
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (ValueError, RecursionError):
            raise _invalid('Expected a valid UTF-8 JSON object.') from None
        return payload

    def _dispatch(self):
        self._check_origin()
        path = self.path.partition('?')[0]
        if self.command == 'POST':
            try:
                payload = self._body()
            except RequestError as exc:
                if path == '/api/orders/csv' and exc.status == 413:
                    with self.server.lock:
                        self.server.count_rejection()
                raise
            with self.server.lock:
                return self.server.mutate(path, payload)
        if path == '/favicon.ico':
            self._send(200, 'image/svg+xml', FAVICON)
            return None
        if path in ASSETS:
            name, mime = ASSETS[path]
            asset = (STATIC / name).resolve()
            if asset.parent != STATIC.resolve() or not asset.is_file():
                raise RequestError(404, 'NOT_FOUND', 'Asset not found.')
            self._send(200, mime, asset.read_bytes())
            return None
        if path == '/api/health':
            return {'status': 'ok'}
        if path == '/api/benchmark':
            return _benchmark()
        if path == '/api/comparison':
            return comparison.get_workflow_comparison()
        with self.server.lock:
            return self.server.read(path)

    def _handle(self):
        self.close_connection = True
        try:
            result = self._dispatch()
            if result is not None:
                self._json(200, result)
        except RequestError as exc:
            self._error(exc.status, exc.code, str(exc))
        except storage.CSVValidationError as exc:
            errors, omitted = _csv_diagnostics(exc.errors)
            message = 'Correct the listed rows and retry.'
            if omitted:
                message += f' {omitted} additional errors omitted.'
            self._error(422, 'CSV_VALIDATION_FAILED', message,
                        errors=errors, omitted_errors=omitted)
        except remediation.RemediationError as exc:
            messages = {
                'DUPLICATE_APPROVAL': 'This incident has already been resolved.',
                'STALE_REVISION': 'Pipeline data changed. Run the sandbox again.',
                'UNVALIDATED_REPAIR': 'Validate this template before approval.',
                'POST_CHECK_FAILED': 'Recovery validation changed. Review a new dry-run.',
                'INVALID_TEMPLATE_REQUEST': 'Choose a supported template and request format.',
                'INCIDENT_NOT_FOUND': 'Incident not found.',
            }
            self._error(exc.status, exc.code, messages.get(exc.code, 'Repair refused. Refresh the incident.'))
        except (BrokenPipeError, ConnectionResetError):
            return
        except TimeoutError:
            self._error(408, 'REQUEST_TIMEOUT', 'Request timed out.')
        except Exception:
            logging.exception('DataGuard request failed')
            self._error(500, 'INTERNAL_ERROR', 'Unable to complete the request. Refresh pipeline state.')

    do_GET = _handle
    do_POST = _handle


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the local DataGuard console.')
    parser.add_argument('--host', default='127.0.0.1',
                        choices=('127.0.0.1', 'localhost', '0.0.0.0'),
                        help='Use 0.0.0.0 only inside a loopback-published container.')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--db', default='data/dataguard.db')
    parser.add_argument('--benchmark', action='store_true',
                        help='Print held-out benchmark JSON and exit.')
    args = parser.parse_args(argv)
    if args.benchmark:
        print(json.dumps(_benchmark(), indent=2, allow_nan=False), flush=True)
        return
    if not 0 <= args.port <= 65535:
        parser.error('Port must be between 0 and 65535.')
    with DataGuardServer((args.host, args.port), args.db) as server:
        print(f'DATAGUARD_LISTENING http://{args.host}:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
