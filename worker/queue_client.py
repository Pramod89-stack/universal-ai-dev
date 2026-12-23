"""Hardened hosted-worker lifecycle client.

The client speaks only to the API over TLS, follows no redirects, bounds every
response, renews its lease every third of the lease interval, and never reports
success after a lost lease or cancellation. It does not execute project code by
itself: an explicit fixed-interface executor must be supplied.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import random
import re
import signal
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone

SUPPORTED_JOB_TYPES = frozenset({'approved_workflow'})
SUPPORTED_PAYLOADS = {'approved_workflow': {'operation': 'approved_workflow_review'}}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TRANSFER_BYTES = 25_000_000
MAX_REQUEST_BYTES = 34_000_000
MAX_FILES = 500
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 20_000_000
SNAPSHOT_FORMAT = 'uad-snapshot-v1'
_ID = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_SHA256 = re.compile(r'^[0-9a-f]{64}$')


class LeaseLost(RuntimeError):
    pass


class JobCancelled(RuntimeError):
    pass


class ProtocolError(ValueError):
    pass


def job_is_supported(job):
    payload = job.get('payload')
    if isinstance(payload, str):
        try: payload = json.loads(payload)
        except (TypeError, ValueError): return False
    return job.get('job_type') in SUPPORTED_JOB_TYPES and payload == SUPPORTED_PAYLOADS.get(job.get('job_type'))


def _job_id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ProtocolError('Invalid job identity.')
    return value


def _generation(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ProtocolError('Invalid attempt generation.') from None
    if value < 0:
        raise ProtocolError('Invalid attempt generation.')
    return value


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _safe_path(value):
    if (not isinstance(value, str) or not value or len(value) > 512 or '\x00' in value
            or '\\' in value or value.startswith('/') or re.match(r'^[A-Za-z]:', value)):
        raise ProtocolError('Invalid snapshot file path.')
    parts = value.split('/')
    if len(parts) > 20 or any(part in ('', '.', '..', '.git') for part in parts):
        raise ProtocolError('Invalid snapshot file path.')
    return '/'.join(parts)


def snapshot_manifest_digest(archive_bytes):
    """Validate a downloaded snapshot and return its canonical manifest digest.

    The worker must not trust the archive digest header alone. This independently
    checks member names, limits, sizes, per-file digests, and the manifest before
    project content is exposed to an executor.
    """
    if not isinstance(archive_bytes, (bytes, bytearray)):
        raise ProtocolError('Invalid snapshot archive.')
    archive_bytes = bytes(archive_bytes)
    if not archive_bytes or len(archive_bytes) > MAX_TRANSFER_BYTES:
        raise ProtocolError('Snapshot archive exceeds the size limit.')
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            names = archive.namelist()
            if len(names) > MAX_FILES + 1 or len(set(names)) != len(names):
                raise ProtocolError('Invalid snapshot archive member list.')
            if 'manifest.json' not in names:
                raise ProtocolError('Snapshot archive has no manifest.')
            manifest_info = archive.getinfo('manifest.json')
            if manifest_info.is_dir() or manifest_info.flag_bits & 0x1:
                raise ProtocolError('Encrypted or directory snapshot manifest is not allowed.')
            if manifest_info.file_size < 0 or manifest_info.file_size > 2_000_000:
                raise ProtocolError('Snapshot manifest is too large.')
            raw_manifest = archive.read('manifest.json')
            if len(raw_manifest) > 2_000_000:
                raise ProtocolError('Snapshot manifest is too large.')
            try:
                manifest = json.loads(raw_manifest)
            except (TypeError, ValueError):
                raise ProtocolError('Snapshot manifest is invalid.') from None
            if not isinstance(manifest, dict) or manifest.get('format') != SNAPSHOT_FORMAT:
                raise ProtocolError('Unsupported snapshot archive format.')
            declared = manifest.get('files')
            if not isinstance(declared, list) or len(declared) > MAX_FILES:
                raise ProtocolError('Snapshot manifest exceeds the file count limit.')
            expected_names = {'manifest.json'}
            entries = []
            total = 0
            seen = set()
            for item in declared:
                if not isinstance(item, dict):
                    raise ProtocolError('Snapshot manifest entry is invalid.')
                path = _safe_path(item.get('path'))
                if path in seen:
                    raise ProtocolError('Duplicate path in snapshot manifest.')
                seen.add(path)
                name = 'files/' + path
                if name not in names or name in expected_names:
                    raise ProtocolError('Snapshot manifest references a missing or duplicate member.')
                expected_names.add(name)
                info = archive.getinfo(name)
                if info.is_dir() or info.flag_bits & 0x1:
                    raise ProtocolError('Encrypted or directory snapshot members are not allowed.')
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ProtocolError('Symlinks are not allowed in snapshots.')
                if info.file_size < 0 or info.file_size > MAX_FILE_BYTES or info.compress_size < 0:
                    raise ProtocolError('A snapshot member exceeds the size limit.')
                total += info.file_size
                if total > MAX_TOTAL_BYTES:
                    raise ProtocolError('Snapshot exceeds the total size limit.')
                data = archive.read(name)
                if len(data) != info.file_size or len(data) != item.get('size'):
                    raise ProtocolError('Snapshot member size does not match its manifest.')
                digest = _sha256(data)
                if not hmac.compare_digest(digest, str(item.get('sha256', ''))):
                    raise ProtocolError('Snapshot member digest does not match its manifest.')
                entries.append({'path': path, 'sha256': digest, 'size': len(data)})
            if set(names) != expected_names:
                raise ProtocolError('Unexpected snapshot archive members.')
    except ProtocolError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ProtocolError('Invalid snapshot archive.') from exc
    entries.sort(key=lambda item: item['path'])
    return _sha256(_canonical({'format': SNAPSHOT_FORMAT, 'files': entries}))


def _lease_duration(job, fallback=None):
    """Use the server-issued lease window when the claim response provides it."""
    lease_end = _parse_time(job.get('lease_expires_at'))
    heartbeat = _parse_time(job.get('heartbeat_at'))
    if lease_end is not None and heartbeat is not None:
        seconds = (lease_end - heartbeat).total_seconds()
        if 0 < seconds <= 24 * 3600:
            return seconds
    return fallback


def _parse_time(value):
    if not value: return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def backoff_delay(attempt, base=1.0, maximum=30.0, rng=None):
    """Bounded exponential backoff with full jitter."""
    attempt = max(0, int(attempt))
    rng = rng or random
    ceiling = min(float(maximum), float(base) * (2 ** min(attempt, 16)))
    return max(0.0, rng.uniform(0, ceiling))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'Redirects are not permitted.', headers, fp)


class QueueClient:
    def __init__(self, api_url, token, worker_id=None, timeout=10, *, allow_insecure_http=None,
                 max_response_bytes=MAX_RESPONSE_BYTES, opener=None):
        if not isinstance(api_url, str) or not api_url.strip():
            raise ProtocolError('A worker API URL is required.')
        parsed = urllib.parse.urlsplit(api_url.strip())
        if parsed.scheme not in {'https', 'http'} or not parsed.hostname or parsed.username or parsed.password:
            raise ProtocolError('Worker API URL must be an HTTPS origin.')
        if allow_insecure_http is None:
            allow_insecure_http = os.environ.get('UAD_WORKER_ALLOW_INSECURE_HTTP', '').lower() in {'1', 'true', 'yes'}
        loopback = parsed.hostname in {'127.0.0.1', '::1', 'localhost'}
        if parsed.scheme != 'https' and not (allow_insecure_http and loopback):
            raise ProtocolError('Worker API URL must use TLS.')
        if not token or not isinstance(token, str):
            raise ProtocolError('A worker credential is required.')
        self.api_url = api_url.rstrip('/')
        self.token = token
        self.worker_id = worker_id or f'{socket.gethostname()}-{uuid.uuid4()}'
        self.timeout = max(1, min(float(timeout), 60))
        self.max_response_bytes = max(1024, int(max_response_bytes))
        self.opener = opener or urllib.request.build_opener(_NoRedirect())

    def _request_response(self, path, payload, *, max_response_bytes=None):
        if not isinstance(path, str) or not path.startswith('/api/internal/queue/') or '..' in path:
            raise ProtocolError('Invalid queue endpoint.')
        body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        if len(body) > MAX_REQUEST_BYTES:
            raise ProtocolError('Request body exceeds the size limit.')
        limit = max_response_bytes or self.max_response_bytes
        request = urllib.request.Request(
            self.api_url + path, data=body,
            headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                     'Authorization': 'Bearer ' + self.token,
                     'User-Agent': 'uad-worker/1'},
            method='POST',
        )
        with self.opener.open(request, timeout=self.timeout) as response:
            headers = {str(key).lower(): value for key, value in response.headers.items()}
            length = headers.get('content-length')
            if length is not None:
                try:
                    if int(length) > limit:
                        raise ProtocolError('Response exceeds the size limit.')
                except ValueError:
                    raise ProtocolError('Invalid response length.')
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ProtocolError('Response exceeds the size limit.')
        return data, headers

    def _request(self, path, payload, *, max_response_bytes=None):
        return self._request_response(path, payload, max_response_bytes=max_response_bytes)[0]

    def call(self, path, payload):
        data = self._request(path, payload)
        try: result = json.loads(data)
        except (TypeError, ValueError): raise ProtocolError('Worker API returned invalid JSON.') from None
        if not isinstance(result, dict): raise ProtocolError('Worker API returned an invalid response.')
        return result

    def claim_envelope(self):
        result = self.call('/api/internal/queue/claim', {'worker_id': self.worker_id})
        if 'job' not in result:
            raise ProtocolError('Worker API claim response has no job field.')
        job = result.get('job')
        transfer = result.get('transfer')
        if job is not None and not isinstance(job, dict):
            raise ProtocolError('Worker API returned an invalid claimed job.')
        if transfer is not None and not isinstance(transfer, dict):
            raise ProtocolError('Worker API returned invalid transfer authorization.')
        return {'job': job, 'transfer': transfer}

    def claim(self):
        return self.claim_envelope()['job']

    def transfer_tokens(self, job_id, attempt_generation):
        result = self.call(f'/api/internal/queue/{_job_id(job_id)}/transfer', {
            'worker_id': self.worker_id,
            'attempt_generation': _generation(attempt_generation),
        })
        transfer = result.get('transfer')
        if not isinstance(transfer, dict):
            raise ProtocolError('Worker API returned invalid transfer authorization.')
        return transfer

    def acknowledge(self, job_id, attempt_generation=None):
        return self.call(f'/api/internal/queue/{_job_id(job_id)}/ack',
                         {'worker_id': self.worker_id, 'attempt_generation': attempt_generation})

    def heartbeat(self, job_id, attempt_generation=None):
        return self.call(f'/api/internal/queue/{_job_id(job_id)}/heartbeat',
                         {'worker_id': self.worker_id, 'attempt_generation': attempt_generation})

    def finish(self, job_id, error=None, *, retryable=True, attempt_generation=None):
        return self.call(f'/api/internal/queue/{_job_id(job_id)}/finish',
                         {'worker_id': self.worker_id, 'attempt_generation': attempt_generation,
                          'error': (str(error)[:4000] if error is not None else None), 'retryable': bool(retryable)})

    def download_snapshot(self, job_id, attempt_generation, transfer_token):
        generation = _generation(attempt_generation)
        data, headers = self._request_response(
            f'/api/internal/queue/{_job_id(job_id)}/snapshot',
            {'worker_id': self.worker_id, 'attempt_generation': generation,
             'transfer_token': transfer_token},
            max_response_bytes=MAX_TRANSFER_BYTES,
        )
        archive_digest = headers.get('x-uad-archive-digest', '')
        manifest_digest = headers.get('x-uad-snapshot-digest', '')
        if not _SHA256.fullmatch(archive_digest) or not _SHA256.fullmatch(manifest_digest):
            raise ProtocolError('Snapshot response is missing valid digest headers.')
        if not hmac.compare_digest(_sha256(data), archive_digest):
            raise ProtocolError('Snapshot archive digest does not match the response header.')
        computed_manifest = snapshot_manifest_digest(data)
        if not hmac.compare_digest(computed_manifest, manifest_digest):
            raise ProtocolError('Snapshot manifest digest does not match the response header.')
        return {'archive': data, 'archive_digest': archive_digest,
                'manifest_digest': manifest_digest}

    def snapshot(self, job_id, attempt_generation, transfer_token):
        return self.download_snapshot(job_id, attempt_generation, transfer_token)['archive']

    def upload_result(self, job_id, attempt_generation, transfer_token, base_snapshot_digest, archive):
        generation = _generation(attempt_generation)
        if not isinstance(archive, (bytes, bytearray)):
            raise ProtocolError('Result archive must be bytes.')
        if len(archive) > MAX_TRANSFER_BYTES:
            raise ProtocolError('Result archive exceeds the size limit.')
        if not isinstance(base_snapshot_digest, str) or not _SHA256.fullmatch(base_snapshot_digest):
            raise ProtocolError('Invalid base snapshot digest.')
        return self.call(f'/api/internal/queue/{_job_id(job_id)}/result', {
            'worker_id': self.worker_id,
            'attempt_generation': generation,
            'transfer_token': transfer_token,
            'base_snapshot_digest': base_snapshot_digest,
            'result_archive_base64': base64.b64encode(bytes(archive)).decode('ascii'),
        })


class JobLifecycle:
    """Claim -> ack -> heartbeat/cancel polling -> executor -> finish."""

    def __init__(self, client, job, executor, *, lease_seconds=60, stop_event=None,
                 sleep=time.sleep, clock=time.monotonic, heartbeat_interval=None, transfer=None):
        self.client = client
        self.job = job
        self.executor = executor
        self.lease_seconds = max(15, int(lease_seconds))
        self.stop_event = stop_event or threading.Event()
        self.sleep = sleep
        self.clock = clock
        self.heartbeat_interval = heartbeat_interval
        self.transfer = transfer

    def run(self):
        job = self.job
        if not isinstance(job, dict):
            raise ProtocolError('Claimed job is invalid.')
        job_id = _job_id(job.get('id'))
        generation = job.get('attempt_generation')
        if not isinstance(generation, int) or generation < 0:
            raise ProtocolError('Claimed job has no attempt generation.')
        # Prefer the lease window written by the server over a possibly
        # mismatched worker environment. A shorter server lease otherwise
        # expires before the first local heartbeat.
        server_lease = _lease_duration(job)
        if server_lease is not None:
            self.lease_seconds = max(1, int(server_lease))
        ack = self.client.acknowledge(job_id, attempt_generation=generation)
        if ack.get('state') == 'cancelled':
            return 'cancelled'
        cancelled = threading.Event()
        lease_lost = threading.Event()
        stop_heartbeat = threading.Event()
        interval = max(0.01, float(self.heartbeat_interval)) if self.heartbeat_interval is not None else max(1.0, self.lease_seconds / 3.0)
        interval = min(interval, max(1.0, self.lease_seconds * 0.8))
        local_lease = self.clock() + self.lease_seconds

        def beat():
            nonlocal local_lease
            consecutive_failures = 0
            while not stop_heartbeat.wait(interval):
                if self.clock() > local_lease:
                    lease_lost.set()
                    cancelled.set()
                    return
                try:
                    result = self.client.heartbeat(job_id, attempt_generation=generation)
                    consecutive_failures = 0
                    if result.get('valid') is not True:
                        lease_lost.set()
                        cancelled.set()
                        return
                    if result.get('cancel_requested'):
                        cancelled.set()
                        return
                    remaining = result.get('lease_remaining_seconds')
                    if isinstance(remaining, (int, float)) and remaining > 0:
                        local_lease = self.clock() + max(1.0, float(remaining))
                    else:
                        local_lease = self.clock() + self.lease_seconds
                except Exception:
                    consecutive_failures += 1
                    # A transient API failure is tolerated only until the
                    # locally known lease window is exhausted.
                    if consecutive_failures >= 3 and self.clock() > local_lease:
                        lease_lost.set()
                        cancelled.set()
                        return

        heartbeat = threading.Thread(target=beat, name='job-heartbeat', daemon=True)
        heartbeat.start()
        deadline = _parse_time(job.get('deadline_at'))
        result = None
        execute_error = None
        try:
            if deadline is not None and deadline <= datetime.now(timezone.utc):
                raise JobCancelled('Execution deadline already expired.')
            result = self.executor.run(job, cancel_event=cancelled, stop_event=self.stop_event)
            if not isinstance(result, dict):
                raise ProtocolError('Executor returned an invalid result.')
        except JobCancelled as exc:
            execute_error = exc
        except Exception as exc:
            execute_error = exc
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=2)

        if lease_lost.is_set():
            raise LeaseLost('Lease was lost; no success or failure is reported for this attempt.')
        if self.stop_event.is_set():
            self._finish_failure(job_id, generation, 'Worker shutting down; job released for recovery.', retryable=True)
            raise JobCancelled('Worker shut down during execution.')
        if cancelled.is_set():
            self._finish_failure(job_id, generation, 'Cancellation was requested.', retryable=False)
            return 'cancelled'
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            self._finish_failure(job_id, generation, 'Execution deadline exceeded locally.', retryable=True)
            raise JobCancelled('Execution deadline exceeded.')
        if execute_error is not None:
            self._finish_failure(job_id, generation, f'{type(execute_error).__name__}: {execute_error}', retryable=True)
            return 'failed'
        if result.get('success') is not True:
            error = result.get('error') or 'Executor reported failure.'
            state = self._finish_state(self.client.finish(
                job_id, str(error), retryable=bool(result.get('retryable', True)),
                attempt_generation=generation), default='failed')
            return 'cancelled' if state == 'cancelled' else 'failed'
        # Final check immediately before success. Cancellation may have arrived
        # while the executor was returning.
        if cancelled.is_set() or lease_lost.is_set() or self.stop_event.is_set():
            self._finish_failure(job_id, generation, 'Job was cancelled before success could be reported.', retryable=False)
            return 'cancelled'
        state = self._finish_state(self.client.finish(job_id, attempt_generation=generation))
        if state not in {'completed', 'cancelled', 'failed'}:
            raise ProtocolError('Worker API returned an unexpected finish state.')
        return state

    @staticmethod
    def _finish_state(response, *, default=None):
        state = response.get('state') if isinstance(response, dict) else response
        if not isinstance(state, str) or state not in {
                'queued', 'claimed', 'running', 'completed', 'failed', 'cancelled'}:
            if default is not None:
                return default
            raise ProtocolError('Worker API returned an invalid finish state.')
        return state

    def _finish_failure(self, job_id, generation, message, *, retryable):
        try:
            self.client.finish(job_id, message, retryable=retryable, attempt_generation=generation)
        except Exception:
            # Never turn a failed release into a success report.
            pass


def process_job(client, job, executor=None, *, lease_seconds=60, stop_event=None,
                transfer=None, heartbeat_interval=None):
    """Validate before acknowledging. Unknown work is failed explicitly.

    Without an executor, this remains a fail-closed control-plane client and
    does not run project code.
    """
    job_id = job.get('id') if isinstance(job, dict) else None
    if not job_id: raise ValueError('Claimed job has no identity.')
    generation = job.get('attempt_generation')
    if not job_is_supported(job):
        return client.finish(job_id, 'Unsupported job type or payload; refusing to acknowledge.',
                             retryable=False, attempt_generation=generation)
    if executor is None:
        state = client.acknowledge(job_id, attempt_generation=generation).get('state')
        if state == 'cancelled': return state
        # No safe handler is registered. Do not execute payloads.
        return client.finish(job_id, 'No safe job handler is registered; hosted execution remains disabled.',
                             retryable=False, attempt_generation=generation)
    return JobLifecycle(client, job, executor, lease_seconds=lease_seconds,
                        stop_event=stop_event, transfer=transfer,
                        heartbeat_interval=heartbeat_interval).run()


def poll(stop_event, client=None, executor=None):
    if client is None:
        url = os.environ.get('UAD_API_URL', '').rstrip('/')
        token = os.environ.get('UAD_WORKER_CREDENTIAL') or os.environ.get('UAD_WORKER_TOKEN', '')
        if not url or not token: return
        client = QueueClient(url, token, worker_id=os.environ.get('UAD_WORKER_ID') or None)
    lease = max(15, int(os.environ.get('UAD_JOB_LEASE_SECONDS', '60')))
    try:
        heartbeat_interval = float(os.environ.get('UAD_JOB_HEARTBEAT_SECONDS', '') or 0)
    except ValueError:
        heartbeat_interval = None
    if heartbeat_interval is not None and heartbeat_interval <= 0:
        heartbeat_interval = None
    attempt = 0
    while not stop_event.is_set():
        try:
            if hasattr(client, 'claim_envelope'):
                envelope = client.claim_envelope()
            else:
                envelope = {'job': client.claim(), 'transfer': None}
            job = envelope.get('job')
            transfer = envelope.get('transfer')
            attempt = 0
            if not job:
                stop_event.wait(2)
                continue
            if transfer is not None and isinstance(job, dict):
                job = dict(job)
                job['transfer'] = transfer
            process_job(client, job, executor, lease_seconds=lease,
                        stop_event=stop_event, transfer=transfer,
                        heartbeat_interval=heartbeat_interval)
        except LeaseLost:
            # Do not touch the server again; the queue owns recovery.
            if not stop_event.is_set(): stop_event.wait(1)
        except JobCancelled:
            # A deadline can cancel one attempt without stopping the worker.
            # Shutdown already sets stop_event, so the loop exits naturally.
            if not stop_event.is_set(): stop_event.wait(1)
        except (urllib.error.URLError, TimeoutError, OSError, ProtocolError, ValueError):
            if not stop_event.is_set():
                stop_event.wait(backoff_delay(attempt))
                attempt += 1


def run(executor=None):
    stop_event = threading.Event()
    def stop(_sig, _frame): stop_event.set()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    poll(stop_event, executor=executor)


if __name__ == '__main__':
    run()
