"""Authorization and token-scope tests for worker snapshot/result endpoints.

These tests exercise the API boundary with the queue/PostgreSQL lookup mocked.
Token verification, size checks, and base64 validation remain the real code.
"""
import base64
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app import config, transfer
from app.api import worker_queue

SECRET = 'shared-worker-secret'
TRANSFER_SECRET = 't' * 48
JOB = 'job-1'
WORKER = 'worker-1'
GEN = 2
OWNER = 7
PROJECT = 'p' * 32


def auth():
    return 'Bearer ' + SECRET


def job(**overrides):
    value = {'id': JOB, 'owner_id': OWNER, 'project_id': PROJECT, 'worker_id': WORKER,
             'workflow_id': 11, 'attempt_generation': GEN}
    value.update(overrides)
    return value


def token(direction='download', *, job_id=JOB, worker_id=WORKER, generation=GEN, max_bytes=None):
    return transfer.issue_token(job_id, worker_id, generation, direction, max_bytes=max_bytes)


def snapshot_body(value):
    return worker_queue.SnapshotInput(worker_id=WORKER, attempt_generation=GEN, transfer_token=value)


def result_body(value, *, digest='0' * 64, archive=b'result'):
    return worker_queue.ResultInput(
        worker_id=WORKER, attempt_generation=GEN, transfer_token=value,
        base_snapshot_digest=digest,
        result_archive_base64=base64.b64encode(archive).decode('ascii'),
    )


class WorkerTransferEndpointTests(unittest.TestCase):
    def setUp(self):
        patches = [
            patch.object(config, 'JOB_WORKER_TOKEN', SECRET),
            patch.object(config, 'TRANSFER_SECRET', TRANSFER_SECRET),
            patch.object(config, 'MAX_RESULT_BYTES', 1_000_000),
            patch.object(worker_queue.worker_auth, 'authenticate',
                         return_value={'worker_id': WORKER, 'bootstrap': True}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_transfer_endpoints_require_bearer_authentication(self):
        with self.assertRaises(HTTPException) as raised:
            worker_queue.snapshot(JOB, snapshot_body(token()), None)
        self.assertEqual(raised.exception.status_code, 401)

    def test_snapshot_rejects_tokens_scoped_to_another_job_worker_generation_or_direction(self):
        for value in (token(job_id='job-2'), token(worker_id='worker-2'),
                      token(generation=GEN + 1), token('upload')):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.snapshot(JOB, snapshot_body(value), auth())
            self.assertEqual(raised.exception.status_code, 403)
            self.assertIn('scoped', str(raised.exception.detail).lower())

    def test_snapshot_rejects_non_ascii_tokens_without_server_error(self):
        with self.assertRaises(HTTPException) as raised:
            worker_queue.snapshot(JOB, snapshot_body('é' + token()), auth())
        self.assertEqual(raised.exception.status_code, 403)

    def test_snapshot_rejects_a_job_without_a_cloud_project(self):
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job(project_id=None)):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.snapshot(JOB, snapshot_body(token()), auth())
        self.assertEqual(raised.exception.status_code, 409)

    def test_snapshot_streams_digest_headers_and_registers_the_base(self):
        metadata = {'manifest_digest': 'm' * 64, 'archive_digest': 'a' * 64, 'files': 1}
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()), \
                patch.object(worker_queue.storage, 'get_storage', return_value=object()), \
                patch.object(worker_queue.transfer, 'snapshot_from_storage',
                             return_value=(b'zipbytes', metadata, [])), \
                patch.object(worker_queue.reviews, 'register_snapshot') as register:
            response = worker_queue.snapshot(JOB, snapshot_body(token()), auth())
        self.assertIsInstance(response, StreamingResponse)
        self.assertEqual(response.media_type, 'application/zip')
        self.assertEqual(response.headers['content-length'], str(len(b'zipbytes')))
        self.assertEqual(response.headers['x-uad-snapshot-digest'], metadata['manifest_digest'])
        self.assertEqual(response.headers['x-uad-archive-digest'], metadata['archive_digest'])
        self.assertEqual(response.headers['cache-control'], 'no-store')
        register.assert_called_once()
        registered_job, registered_archive, registered_metadata = register.call_args.args
        self.assertEqual(registered_job['id'], JOB)
        self.assertEqual(registered_archive, b'zipbytes')
        self.assertEqual(registered_metadata, metadata)

    def test_result_rejects_a_download_token_or_another_job(self):
        for value in (token('download'), token(job_id='job-2')):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.result(JOB, result_body(value), auth())
            self.assertEqual(raised.exception.status_code, 403)
            self.assertIn('scoped', str(raised.exception.detail).lower())

    def test_result_requires_an_issued_base_snapshot(self):
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()), \
                patch.object(worker_queue.artifacts, 'get_artifact_store') as store:
            store.return_value.get.return_value = None
            with self.assertRaises(HTTPException) as raised:
                worker_queue.result(JOB, result_body(token('upload')), auth())
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn('base snapshot', str(raised.exception.detail).lower())

    def test_result_rejects_an_oversized_archive_before_decoding(self):
        with patch.object(config, 'MAX_RESULT_BYTES', 10), \
                patch.object(worker_queue.jobs, 'worker_job', return_value=job()):
            body = result_body(token('upload'))
            body.result_archive_base64 = 'A' * 64
            with self.assertRaises(HTTPException) as raised:
                worker_queue.result(JOB, body, auth())
        self.assertEqual(raised.exception.status_code, 413)

    def test_result_enforces_the_byte_limit_embedded_in_the_upload_token(self):
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.result(JOB, result_body(token('upload', max_bytes=8),
                                                     archive=b'too-large'), auth())
        self.assertEqual(raised.exception.status_code, 413)
        self.assertIn('size limit', str(raised.exception.detail).lower())

    def test_result_rejects_invalid_base64(self):
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()):
            body = result_body(token('upload'))
            body.result_archive_base64 = 'not-valid-base64!!'
            with self.assertRaises(HTTPException) as raised:
                worker_queue.result(JOB, body, auth())
        self.assertEqual(raised.exception.status_code, 400)

    def test_result_accepts_an_upload_token_and_records_a_private_review(self):
        summary = {'status': 'pending', 'changes': 1}
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()), \
                patch.object(worker_queue.artifacts, 'get_artifact_store') as store, \
                patch.object(worker_queue.reviews, 'record_result', return_value=summary) as record:
            store.return_value.get.return_value = b'base-archive'
            response = worker_queue.result(JOB, result_body(token('upload')), auth())
        self.assertEqual(response, {'result': summary})
        record.assert_called_once()
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs['owner_id'], OWNER)
        self.assertEqual(kwargs['base_archive'], b'base-archive')
        self.assertEqual(kwargs['result_archive'], b'result')
        self.assertEqual(kwargs['base_snapshot_digest'], '0' * 64)

    def test_transfer_endpoint_issues_fresh_scoped_tokens_for_the_active_attempt(self):
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()) as authorize:
            response = worker_queue.transfer_tokens(
                JOB, worker_queue.TransferInput(worker_id=WORKER, attempt_generation=GEN), auth())
        authorize.assert_called_once_with(JOB, WORKER, generation=GEN)
        tokens = response['transfer']
        download = transfer.verify_token(tokens['snapshot'], job_id=JOB, worker_id=WORKER,
                                         generation=GEN, direction='download')
        upload = transfer.verify_token(tokens['result'], job_id=JOB, worker_id=WORKER,
                                       generation=GEN, direction='upload')
        self.assertEqual(download['max_bytes'], transfer.MAX_ARCHIVE_BYTES)
        self.assertEqual(upload['max_bytes'], config.MAX_RESULT_BYTES)

    def test_transfer_endpoint_requires_authentication_and_an_active_lease(self):
        body = worker_queue.TransferInput(worker_id=WORKER, attempt_generation=GEN)
        with self.assertRaises(HTTPException) as raised:
            worker_queue.transfer_tokens(JOB, body, None)
        self.assertEqual(raised.exception.status_code, 401)
        with patch.object(worker_queue.jobs, 'worker_job',
                          side_effect=worker_queue.jobs.JobError('Job lease is no longer valid.')):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.transfer_tokens(JOB, body, auth())
        self.assertEqual(raised.exception.status_code, 409)

    def test_transfer_endpoint_fails_closed_without_a_transfer_secret(self):
        body = worker_queue.TransferInput(worker_id=WORKER, attempt_generation=GEN)
        with patch.object(worker_queue.jobs, 'worker_job', return_value=job()), \
                patch.object(worker_queue.transfer, 'is_transfer_configured', return_value=False):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.transfer_tokens(JOB, body, auth())
        self.assertEqual(raised.exception.status_code, 503)

    def test_claim_fails_closed_when_the_production_gate_is_closed(self):
        with patch.object(config, 'IS_PRODUCTION', True), \
                patch.object(config, 'HOSTED_EXECUTION_ENABLED', False):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.claim(worker_queue.WorkerInput(worker_id=WORKER), auth())
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn('disabled', str(raised.exception.detail).lower())


if __name__ == '__main__':
    unittest.main()
