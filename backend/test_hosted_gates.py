"""Production hosted-execution gates and emergency stop tests."""
import os
import unittest
from unittest.mock import patch

from app import config

FLAGS = {name: True for name in config.VERIFICATION_FLAGS}


def valid_config(**overrides):
    values = dict(
        IS_PRODUCTION=True, EMERGENCY_STOP=False, HOSTED_EXECUTION_ENABLED=True,
        ALLOW_RESULT_APPLY=True, DATABASE_BACKEND='postgresql',
        DATABASE_URL='postgresql://uad@db.example/uad?sslmode=verify-full',
        TRANSFER_SECRET='t' * 48, JOB_ALLOW_SHARED_WORKER_TOKEN=False, JOB_WORKER_TOKEN='',
        SANDBOX_ENABLED=True, SANDBOX_BACKEND='kubernetes', SANDBOX_NAMESPACE='uad-sandbox',
        SANDBOX_RUNTIME_CLASS='gvisor',
        SANDBOX_IMAGE='registry.example/executor@sha256:' + 'a' * 64,
        ARTIFACT_BACKEND='s3', VERIFICATION_FLAGS=dict(FLAGS),
    )
    values.update(overrides)
    return values


class HostedGateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            'UAD_STORAGE_BACKEND': 's3',
            'UAD_S3_BUCKET': 'private-bucket',
            'UAD_S3_ENDPOINT': 'https://storage.example',
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_default_state_is_disabled(self):
        with patch.object(config, 'EMERGENCY_STOP', False), \
                patch.object(config, 'HOSTED_EXECUTION_ENABLED', False):
            gate = config.execution_gate()
        self.assertFalse(gate['enabled'])

    def test_emergency_stop_overrides_everything(self):
        with patch.multiple(config, **valid_config(EMERGENCY_STOP=True)):
            self.assertFalse(config.execution_gate()['enabled'])
        with patch.multiple(config, **valid_config()):
            self.assertTrue(config.execution_gate()['enabled'])
            with patch.object(config, 'EMERGENCY_STOP', True):
                self.assertFalse(config.execution_gate()['enabled'])

    def test_all_flags_are_required(self):
        with patch.multiple(config, **valid_config()):
            self.assertTrue(config.execution_gate()['enabled'])
            missing = dict(FLAGS)
            missing['staging_drill'] = False
            with patch.object(config, 'VERIFICATION_FLAGS', missing):
                gate = config.execution_gate()
                self.assertFalse(gate['enabled'])
                self.assertIn('staging_drill', gate['missing'])

    def test_production_validation_rejects_weak_hosted_settings(self):
        weak = [
            {'DATABASE_BACKEND': 'sqlite'},
            {'DATABASE_URL': 'postgresql://uad@db.example/uad'},
            {'TRANSFER_SECRET': 'short'},
            {'SANDBOX_RUNTIME_CLASS': 'runc'},
            {'SANDBOX_IMAGE': 'registry.example/executor:latest'},
            {'ARTIFACT_BACKEND': 'local'},
            {'JOB_ALLOW_SHARED_WORKER_TOKEN': True},
        ]
        with patch.multiple(config, **valid_config()):
            config.validate_hosted_production_config()
        for override in weak:
            with patch.multiple(config, **valid_config(**override)):
                with self.assertRaises(RuntimeError):
                    config.validate_hosted_production_config()

    def test_apply_requires_its_attested_gate(self):
        flags = dict(FLAGS)
        flags['apply_rollback'] = False
        with patch.multiple(config, **valid_config(VERIFICATION_FLAGS=flags)):
            with self.assertRaisesRegex(RuntimeError, 'apply'):
                config.validate_hosted_production_config()

    def test_disabled_hosted_execution_does_not_require_hosted_services(self):
        with patch.multiple(config, **dict(valid_config(HOSTED_EXECUTION_ENABLED=False,
                                                       ALLOW_RESULT_APPLY=False,
                                                       DATABASE_BACKEND='sqlite',
                                                       DATABASE_URL='', ARTIFACT_BACKEND='local'))):
            config.validate_hosted_production_config()


if __name__ == '__main__':
    unittest.main()
