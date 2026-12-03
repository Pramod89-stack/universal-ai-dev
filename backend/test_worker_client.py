"""Worker queue client regression tests; no job payload is ever executed."""
import importlib.util
import json
import unittest
from pathlib import Path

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


if __name__ == '__main__':
    unittest.main()
