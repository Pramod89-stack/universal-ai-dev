"""Authenticated worker control-plane and owner jobs API regression tests."""
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import config, jobs
from app.api import jobs as jobs_api, worker_queue


class WorkerQueueAuthTests(unittest.TestCase):
    def test_worker_token_is_required_and_compared_exactly(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'):
            worker_queue.authenticate('Bearer worker-secret')
            for supplied in (None, '', 'Bearer wrong', 'worker-secret'):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.authenticate(supplied)
                self.assertEqual(raised.exception.status_code, 401)

    def test_missing_worker_token_fails_closed(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', ''):
            for supplied in (None, '', 'Bearer anything'):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.authenticate(supplied)
                self.assertEqual(raised.exception.status_code, 401)

    def test_claim_rejects_invalid_worker_identity(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'):
            for worker_id in ('', '   ', 'x' * 121):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.claim(worker_queue.WorkerInput(worker_id=worker_id), 'Bearer worker-secret')
                self.assertEqual(raised.exception.status_code, 400)

    def test_authenticate_rejects_padded_identity_before_worker_lookup(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'), \
                patch.object(worker_queue.worker_auth, 'authenticate') as lookup:
            for worker_id in (' worker', 'worker ', '\tworker', 'worker\n'):
                with self.assertRaises(HTTPException) as raised:
                    worker_queue.authenticate('Bearer worker-secret', worker_id)
                self.assertEqual(raised.exception.status_code, 400)
            lookup.assert_not_called()

    def test_claim_uses_authenticated_canonical_identity_and_owner(self):
        identity = {'worker_id': 'worker', 'owner_id': 7, 'bootstrap': False}
        with patch.object(config, 'IS_PRODUCTION', False), \
                patch.object(worker_queue, '_authenticated_identity', return_value=identity), \
                patch.object(jobs, 'claim', return_value=None) as claim:
            result = worker_queue.claim(worker_queue.WorkerInput(worker_id='worker'), 'Bearer credential')
        self.assertEqual(result, {'job': None, 'transfer': None})
        claim.assert_called_once_with('worker', owner_id=7)

    def test_claim_maps_queue_errors_to_service_unavailable(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'), patch.object(jobs, 'claim', side_effect=jobs.JobError('PostgreSQL required.')):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.claim(worker_queue.WorkerInput(worker_id='worker'), 'Bearer worker-secret')
            self.assertEqual(raised.exception.status_code, 503)

    def test_finish_forwards_retryable_flag_and_generation(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'), patch.object(jobs, 'finish', return_value='failed') as finish:
            result = worker_queue.finish('job-1', worker_queue.FinishInput(worker_id='worker', attempt_generation=3, error='permanent', retryable=False), 'Bearer worker-secret')
        self.assertEqual(result, {'state': 'failed'})
        finish.assert_called_once_with('job-1', 'worker', error='permanent', retryable=False, generation=3, require_generation=True)

    def test_heartbeat_maps_queue_errors_to_service_unavailable(self):
        with patch.object(config, 'JOB_WORKER_TOKEN', 'worker-secret'), patch.object(jobs, 'heartbeat', side_effect=jobs.JobError('PostgreSQL required.')):
            with self.assertRaises(HTTPException) as raised:
                worker_queue.heartbeat('job-1', worker_queue.AckInput(worker_id='worker'), 'Bearer worker-secret')
            self.assertEqual(raised.exception.status_code, 503)


class JobsApiTests(unittest.TestCase):
    def test_submit_uses_the_only_supported_job_type(self):
        request = object()
        with patch.object(jobs_api, 'owner', return_value=7), patch.object(jobs_api.jobs, 'submit', return_value={'id': 'job-1'}) as submit:
            result = jobs_api.submit(request, jobs_api.SubmitInput(workflow_id=5))
        self.assertEqual(result, {'job': {'id': 'job-1'}})
        submit.assert_called_once_with(7, None, 5, {'operation': 'approved_workflow_review'}, job_type='approved_workflow')


if __name__ == '__main__':
    unittest.main()
