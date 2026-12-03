"""Hardened worker lifecycle tests: ack, heartbeat, cancellation, fencing, release."""
import importlib.util
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('worker_queue_client_lifecycle', ROOT / 'worker' / 'queue_client.py')
queue_client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue_client)


class FakeClient:
    def __init__(self, heartbeat_results=None, ack_state='running'):
        self.heartbeat_results = list(heartbeat_results or [])
        self.ack_state = ack_state
        self.calls = []
        self.finished = []
        self.lock = threading.Lock()

    def acknowledge(self, job_id, attempt_generation=None):
        self.calls.append(('ack', job_id, attempt_generation))
        return {'state': self.ack_state}

    def heartbeat(self, job_id, attempt_generation=None):
        with self.lock:
            self.calls.append(('heartbeat', job_id, attempt_generation))
            if self.heartbeat_results:
                result = self.heartbeat_results.pop(0)
            else:
                result = {'valid': True, 'cancel_requested': False}
        return result

    def finish(self, job_id, error=None, *, retryable=True, attempt_generation=None):
        self.calls.append(('finish', job_id, error, retryable, attempt_generation))
        self.finished.append((error, retryable))
        return 'completed' if error is None else 'failed'


class SuccessExecutor:
    def run(self, job, *, cancel_event, stop_event):
        return {'success': True}


class CancelWaitingExecutor:
    def run(self, job, *, cancel_event, stop_event):
        cancel_event.wait(2)
        return {'success': True}


class FailureExecutor:
    def __init__(self, retryable):
        self.retryable = retryable

    def run(self, job, *, cancel_event, stop_event):
        return {'success': False, 'error': 'fixed executor failed', 'retryable': self.retryable}


def job(**overrides):
    value = {'id': 'job-123', 'attempt_generation': 3, 'deadline_at': None}
    value.update(overrides)
    return value


class LifecycleTests(unittest.TestCase):
    def lifecycle(self, client, executor, **kwargs):
        kwargs.setdefault('heartbeat_interval', 0.01)
        return queue_client.JobLifecycle(client, job(**kwargs.pop('job_overrides', {})), executor,
                                         lease_seconds=15, **kwargs)

    def test_success_acknowledges_and_finishes_without_error(self):
        client = FakeClient()
        state = self.lifecycle(client, SuccessExecutor()).run()
        self.assertEqual(state, 'completed')
        self.assertEqual(client.calls[0], ('ack', 'job-123', 3))
        self.assertEqual(client.finished, [(None, True)])

    def test_cancellation_stops_execution_and_never_reports_success(self):
        client = FakeClient([{'valid': True, 'cancel_requested': True}])
        state = self.lifecycle(client, CancelWaitingExecutor()).run()
        self.assertEqual(state, 'cancelled')
        self.assertEqual(len(client.finished), 1)
        self.assertIn('Cancellation', client.finished[0][0])
        self.assertFalse(client.finished[0][1])

    def test_lease_loss_stops_execution_without_finish(self):
        client = FakeClient([{'valid': False, 'reason': 'lease'}])
        with self.assertRaises(queue_client.LeaseLost):
            self.lifecycle(client, CancelWaitingExecutor()).run()
        self.assertEqual(client.finished, [])

    def test_permanent_executor_failure_is_reported_as_non_retryable(self):
        client = FakeClient()
        state = self.lifecycle(client, FailureExecutor(False)).run()
        self.assertEqual(state, 'failed')
        self.assertIn('fixed executor failed', client.finished[0][0])
        self.assertFalse(client.finished[0][1])

    def test_shutdown_releases_a_running_job_for_recovery(self):
        client = FakeClient()
        stop = threading.Event()
        stop.set()
        with self.assertRaises(queue_client.JobCancelled):
            self.lifecycle(client, SuccessExecutor(), stop_event=stop).run()
        self.assertEqual(len(client.finished), 1)
        self.assertIn('shutting down', client.finished[0][0])
        self.assertTrue(client.finished[0][1])

    def test_expired_local_deadline_is_not_reported_as_success(self):
        client = FakeClient()
        with self.assertRaises(queue_client.JobCancelled):
            self.lifecycle(client, SuccessExecutor(),
                           job_overrides={'deadline_at': '2000-01-01T00:00:00+00:00'}).run()
        self.assertTrue(all(error is not None for error, _ in client.finished))

    def test_cancelled_ack_does_not_execute(self):
        client = FakeClient(ack_state='cancelled')
        state = self.lifecycle(client, SuccessExecutor()).run()
        self.assertEqual(state, 'cancelled')
        self.assertEqual([call[0] for call in client.calls], ['ack'])


class BackoffAndTransportTests(unittest.TestCase):
    def test_backoff_is_bounded_and_jittered(self):
        class Rng:
            def __init__(self, value): self.value = value
            def uniform(self, low, high): return high if self.value else low

        self.assertEqual(queue_client.backoff_delay(0, base=1, maximum=30, rng=Rng(False)), 0)
        self.assertEqual(queue_client.backoff_delay(0, base=1, maximum=30, rng=Rng(True)), 1)
        self.assertEqual(queue_client.backoff_delay(3, base=1, maximum=5, rng=Rng(True)), 5)

    def test_tls_only_urls_and_no_redirects(self):
        with self.assertRaises(queue_client.ProtocolError):
            queue_client.QueueClient('http://api.example', 'token')
        with self.assertRaises(queue_client.ProtocolError):
            queue_client.QueueClient('ftp://api.example', 'token')
        queue_client.QueueClient('https://api.example', 'token')
        queue_client.QueueClient('http://127.0.0.1:8000', 'token', allow_insecure_http=True)
        handler = queue_client._NoRedirect()
        with self.assertRaises(Exception):
            handler.redirect_request(None, None, 302, 'Found', {}, 'https://evil.example')

    def test_invalid_job_identity_is_rejected_before_network(self):
        client = queue_client.QueueClient('https://api.example', 'token')
        for value in ('../x', 'a/b', '', 'x' * 129):
            with self.assertRaises(queue_client.ProtocolError):
                client.heartbeat(value, attempt_generation=1)


if __name__ == '__main__':
    unittest.main()
