"""Worker queue client regression tests; no job payload is ever executed."""
import importlib.util
import json
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app import transfer

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('worker_queue_client', ROOT / 'worker' / 'queue_client.py')
queue_client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue_client)


class _FakeClient:
    def __init__(self, ack_state='running'):
        self.ack_state = ack_state
        self.calls = []

    def acknowledge(self, job_id, attempt_generation=None):
        self.calls.append(('ack', job_id, attempt_generation))
        return {'state': self.ack_state}

    def finish(self, job_id, error=None, *, retryable=True, attempt_generation=None):
        self.calls.append(('finish', job_id, error, retryable, attempt_generation))
        return 'failed'


class _SuccessExecutor:
    def run(self, job, *, cancel_event, stop_event):
        return {'success': True}


class _FailureExecutor:
    def run(self, job, *, cancel_event, stop_event):
        return {'success': False, 'error': 'executor failed', 'retryable': False}


class _LifecycleClient:
    def __init__(self, finish_response=None):
        self.finish_response = finish_response
        self.finish_calls = []

    def acknowledge(self, job_id, attempt_generation=None):
        return {'state': 'running'}

    def heartbeat(self, job_id, attempt_generation=None):
        return {'valid': True, 'cancel_requested': False}

    def finish(self, job_id, error=None, *, retryable=True, attempt_generation=None):
        self.finish_calls.append((job_id, error, retryable, attempt_generation))
        return self.finish_response


class _StopPollClient:
    def __init__(self, stop):
        self.stop = stop
        self.claims = 0

    def claim(self):
        self.claims += 1
        self.stop.set()
        return None


class _CancellingPollClient:
    def __init__(self, stop):
        self.stop = stop
        self.claims = 0

    def claim(self):
        self.claims += 1
        if self.claims == 1:
            return {'id': 'job-deadline', 'attempt_generation': 0,
                    'deadline_at': '2000-01-01T00:00:00+00:00',
                    'job_type': 'approved_workflow',
                    'payload': {'operation': 'approved_workflow_review'}}
        self.stop.set()
        return None

    def acknowledge(self, job_id, attempt_generation=None):
        return {'state': 'running'}

    def heartbeat(self, job_id, attempt_generation=None):
        return {'valid': True, 'cancel_requested': False}

    def finish(self, job_id, error=None, *, retryable=True, attempt_generation=None):
        return 'failed'


class WorkerClientTests(unittest.TestCase):
    def test_supported_job_is_acknowledged_then_failed_closed(self):
        client = _FakeClient()
        state = queue_client.process_job(client, {'id': 'job-1', 'job_type': 'approved_workflow', 'payload': {'operation': 'approved_workflow_review'}})
        self.assertEqual(state, 'failed')
        self.assertEqual(client.calls[0], ('ack', 'job-1', None))
        self.assertEqual(client.calls[1][0], 'finish')
        self.assertIn('No safe job handler', client.calls[1][2])
        self.assertFalse(client.calls[1][3])

    def test_unknown_job_type_is_failed_without_acknowledgement(self):
        client = _FakeClient()
        state = queue_client.process_job(client, {'id': 'job-2', 'job_type': 'mystery', 'payload': {'operation': 'mystery'}})
        self.assertEqual(state, 'failed')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], 'finish')
        self.assertIn('Unsupported job type', client.calls[0][2])
        self.assertFalse(client.calls[0][3])

    def test_unknown_payload_is_failed_without_acknowledgement(self):
        client = _FakeClient()
        queue_client.process_job(client, {'id': 'job-3', 'job_type': 'approved_workflow', 'payload': {'operation': 'wrong'}})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][0], 'finish')
        self.assertIn('Unsupported job type', client.calls[0][2])

    def test_cancelled_job_is_not_finished(self):
        client = _FakeClient(ack_state='cancelled')
        state = queue_client.process_job(client, {'id': 'job-4', 'job_type': 'approved_workflow', 'payload': {'operation': 'approved_workflow_review'}})
        self.assertEqual(state, 'cancelled')
        self.assertEqual(client.calls, [('ack', 'job-4', None)])

    def test_payload_string_is_parsed_for_support_check(self):
        self.assertTrue(queue_client.job_is_supported({'job_type': 'approved_workflow', 'payload': json.dumps({'operation': 'approved_workflow_review'})}))
        self.assertFalse(queue_client.job_is_supported({'job_type': 'approved_workflow', 'payload': '{not json'}))

    def test_attempt_generation_is_forwarded_to_ack_and_finish(self):
        client = _FakeClient()
        queue_client.process_job(client, {'id': 'job-5', 'job_type': 'approved_workflow', 'payload': {'operation': 'approved_workflow_review'}, 'attempt_generation': 7})
        self.assertEqual(client.calls[0], ('ack', 'job-5', 7))
        self.assertEqual(client.calls[1][4], 7)

    def test_claim_without_identity_is_rejected(self):
        client = _FakeClient()
        with self.assertRaises(ValueError):
            queue_client.process_job(client, {'job_type': 'approved_workflow', 'payload': {'operation': 'approved_workflow_review'}})
        self.assertEqual(client.calls, [])

    def test_poll_survives_an_expired_deadline_and_keeps_claiming(self):
        stop = threading.Event()
        client = _CancellingPollClient(stop)
        with patch.dict(os.environ, {'UAD_API_URL': 'https://api.example',
                                     'UAD_WORKER_CREDENTIAL': 'test-token'}):
            queue_client.poll(stop, client=client, executor=_SuccessExecutor())
        self.assertEqual(client.claims, 2)
        self.assertTrue(stop.is_set())

    def test_poll_uses_injected_client_without_environment_configuration(self):
        stop = threading.Event()
        client = _StopPollClient(stop)
        with patch.dict(os.environ, {}, clear=True):
            queue_client.poll(stop, client=client)
        self.assertEqual(client.claims, 1)

    def test_lifecycle_returns_the_server_confirmed_finish_state(self):
        cases = [
            (_SuccessExecutor(), 'cancelled', 'cancelled'),
            (_SuccessExecutor(), {'state': 'failed'}, 'failed'),
            (_SuccessExecutor(), {'state': 'completed'}, 'completed'),
            (_FailureExecutor(), {'state': 'cancelled'}, 'cancelled'),
            (_FailureExecutor(), 'failed', 'failed'),
        ]
        for executor, response, expected in cases:
            with self.subTest(response=response, executor=type(executor).__name__):
                client = _LifecycleClient(finish_response=response)
                result = queue_client.JobLifecycle(
                    client, {'id': 'job-state', 'attempt_generation': 2}, executor,
                    lease_seconds=15, heartbeat_interval=60,
                ).run()
                self.assertEqual(result, expected)
                self.assertEqual(len(client.finish_calls), 1)


class _Response:
    def __init__(self, data, headers=None):
        self.data = data
        self.headers = headers or {'Content-Length': str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]


class _Opener:
    def __init__(self, data, headers=None):
        self.data = data
        self.headers = headers
        self.request = None
        self.body = None

    def open(self, request, timeout=None):
        self.request = request
        self.body = json.loads(request.data)
        return _Response(self.data, self.headers)


class WorkerTransportTests(unittest.TestCase):
    def client(self, opener):
        return queue_client.QueueClient('https://api.example', 'worker-secret',
                                        worker_id='worker-1', opener=opener)

    def test_claim_envelope_preserves_transfer_tokens_and_claim_returns_the_job(self):
        job = {'id': 'job-1', 'attempt_generation': 2}
        transfer_tokens = {'snapshot': 'download-token', 'result': 'upload-token'}
        body = json.dumps({'job': job, 'transfer': transfer_tokens}).encode()
        client = self.client(_Opener(body))
        self.assertEqual(client.claim_envelope(), {'job': job, 'transfer': transfer_tokens})
        client = self.client(_Opener(body))
        self.assertEqual(client.claim(), job)

    def test_claim_rejects_a_response_without_a_job_field(self):
        client = self.client(_Opener(json.dumps({'transfer': {}}).encode()))
        with self.assertRaises(queue_client.ProtocolError):
            client.claim_envelope()

    def test_transfer_token_refresh_uses_the_shared_endpoint_and_generation(self):
        opener = _Opener(json.dumps({'transfer': {'snapshot': 's', 'result': 'r'}}).encode())
        client = self.client(opener)
        self.assertEqual(client.transfer_tokens('job-1', 4), {'snapshot': 's', 'result': 'r'})
        self.assertTrue(opener.request.full_url.endswith('/api/internal/queue/job-1/transfer'))
        self.assertEqual(opener.body, {'worker_id': 'worker-1', 'attempt_generation': 4})

    def test_snapshot_download_verifies_both_digest_headers(self):
        archive, meta = transfer.build_archive([('src/a.txt', b'content')])
        headers = {'Content-Length': str(len(archive)),
                   'X-UAD-Archive-Digest': meta['archive_digest'],
                   'X-UAD-Snapshot-Digest': meta['manifest_digest']}
        client = self.client(_Opener(archive, headers))
        downloaded = client.download_snapshot('job-1', 2, 'download-token')
        self.assertEqual(downloaded['archive'], archive)
        self.assertEqual(downloaded['archive_digest'], meta['archive_digest'])
        self.assertEqual(downloaded['manifest_digest'], meta['manifest_digest'])
        self.assertEqual(queue_client.snapshot_manifest_digest(archive), meta['manifest_digest'])

    def test_snapshot_download_rejects_tampered_bytes_or_headers(self):
        archive, meta = transfer.build_archive([('src/a.txt', b'content')])
        bad_headers = {'Content-Length': str(len(archive)),
                       'X-UAD-Archive-Digest': '0' * 64,
                       'X-UAD-Snapshot-Digest': meta['manifest_digest']}
        with self.assertRaisesRegex(queue_client.ProtocolError, 'archive digest'):
            self.client(_Opener(archive, bad_headers)).download_snapshot('job-1', 2, 'token')
        tampered = bytearray(archive)
        tampered[-1] ^= 0xFF
        headers = {'Content-Length': str(len(tampered)),
                   'X-UAD-Archive-Digest': meta['archive_digest'],
                   'X-UAD-Snapshot-Digest': meta['manifest_digest']}
        with self.assertRaisesRegex(queue_client.ProtocolError, 'archive digest'):
            self.client(_Opener(bytes(tampered), headers)).download_snapshot('job-1', 2, 'token')
        # A valid archive with a forged manifest digest must still be rejected.
        headers = {'Content-Length': str(len(archive)),
                   'X-UAD-Archive-Digest': meta['archive_digest'],
                   'X-UAD-Snapshot-Digest': '0' * 64}
        with self.assertRaisesRegex(queue_client.ProtocolError, 'manifest digest'):
            self.client(_Opener(archive, headers)).download_snapshot('job-1', 2, 'token')

    def test_upload_result_validates_identity_and_digest_before_network(self):
        opener = _Opener(b'{}')
        client = self.client(opener)
        with self.assertRaises(queue_client.ProtocolError):
            client.upload_result('job-1', 1, 'token', 'not-a-digest', b'archive')
        with self.assertRaises(queue_client.ProtocolError):
            client.upload_result('job-1', -1, 'token', '0' * 64, b'archive')
        self.assertIsNone(opener.request)


if __name__ == '__main__':
    unittest.main()
