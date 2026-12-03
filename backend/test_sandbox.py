"""Sandbox manifest security tests.

Actual gVisor/Kata/Firecracker isolation tests require a real cluster and are
not claimed by these unit tests.
"""
import copy
import unittest
from unittest.mock import patch

from app import config, sandbox

IMAGE = 'registry.example/executor@sha256:' + 'a' * 64


def conf(**overrides):
    values = dict(namespace='uad-sandbox', runtime_class='gvisor', image=IMAGE,
                  limits=sandbox.SandboxLimits(), isolation_verified=True)
    values.update(overrides)
    return sandbox.SandboxConfig(**values)


class SandboxManifestTests(unittest.TestCase):
    def test_manifest_is_non_root_read_only_and_has_no_host_capabilities(self):
        manifest = sandbox.pod_manifest('job-123', conf())
        self.assertTrue(sandbox.validate_manifest(manifest, conf()))
        spec = manifest['spec']['template']['spec']
        self.assertEqual(spec['runtimeClassName'], 'gvisor')
        self.assertFalse(spec['automountServiceAccountToken'])
        self.assertFalse(spec['hostNetwork'])
        self.assertFalse(spec['hostPID'])
        self.assertFalse(spec['hostIPC'])
        container = spec['containers'][0]
        self.assertEqual(container['command'], [sandbox.FIXED_EXECUTOR])
        self.assertEqual(container['args'], list(sandbox.FIXED_ARGS))
        security = container['securityContext']
        self.assertFalse(security['allowPrivilegeEscalation'])
        self.assertFalse(security['privileged'])
        self.assertTrue(security['readOnlyRootFilesystem'])
        self.assertTrue(security['runAsNonRoot'])
        self.assertEqual(security['capabilities']['drop'], ['ALL'])
        self.assertEqual(container['resources']['limits']['memory'], '1Gi')
        self.assertEqual(spec['containers'][0]['volumeMounts'][0]['mountPath'], '/workspace')
        self.assertEqual(manifest['spec']['activeDeadlineSeconds'], 900)
        self.assertEqual(manifest['spec']['ttlSecondsAfterFinished'], 300)
        self.assertNotIn('hostPath', str(manifest))
        self.assertNotIn('docker.sock', str(manifest))

    def test_network_policy_default_denies_both_directions(self):
        policy = sandbox.network_policy('job-123', conf())
        self.assertTrue(sandbox.validate_network_policy(policy))
        self.assertEqual(policy['spec']['ingress'], [])
        self.assertEqual(policy['spec']['egress'], [])

    def test_manifest_validation_rejects_privilege_and_mount_weakening(self):
        mutations = [
            lambda m: m['spec']['template']['spec']['containers'][0]['securityContext'].update(privileged=True),
            lambda m: m['spec']['template']['spec']['containers'][0]['securityContext'].update(readOnlyRootFilesystem=False),
            lambda m: m['spec']['template']['spec'].update(automountServiceAccountToken=True),
            lambda m: m['spec']['template']['spec'].update(hostNetwork=True),
            lambda m: m['spec']['template']['spec'].update(serviceAccountName='default'),
            lambda m: m['spec']['template']['spec']['containers'][0].update(command=['/bin/sh']),
            lambda m: m['spec']['template']['spec']['containers'][0].update(args=['sh', '-c', 'id']),
            lambda m: m['spec']['template']['spec'].update(volumes=[{'name': 'host', 'hostPath': {'path': '/'}}]),
            lambda m: m['spec']['template']['spec'].update(volumes=[{'name': 'token', 'secret': {'secretName': 'x'}}]),
        ]
        base = sandbox.pod_manifest('job-123', conf())
        for mutate in mutations:
            manifest = copy.deepcopy(base)
            mutate(manifest)
            with self.assertRaises(sandbox.SandboxError):
                sandbox.validate_manifest(manifest, conf())

    def test_configuration_requires_digest_pin_and_strong_runtime(self):
        for bad in (conf(runtime_class='runc'), conf(image='registry.example/executor:latest'),
                    conf(namespace='Bad_Namespace'), conf(runtime_class='docker')):
            with self.assertRaises(sandbox.SandboxError):
                sandbox.validate_config(bad)

    def test_network_enabled_is_not_supported(self):
        limits = sandbox.SandboxLimits(network_enabled=True)
        with self.assertRaises(sandbox.SandboxError):
            sandbox.pod_manifest('job-123', conf(limits=limits))


class SandboxFailClosedTests(unittest.TestCase):
    def test_no_adapter_when_disabled_or_unverified(self):
        with patch.object(config, 'SANDBOX_ENABLED', False):
            self.assertIsNone(sandbox.get_sandbox())
        health = sandbox.health()
        self.assertFalse(health['execution_enabled'])
        self.assertFalse(health['docker_isolation_accepted'])

    def test_submit_requires_enabled_verified_adapter(self):
        adapter = sandbox.KubernetesSandbox(conf=conf(isolation_verified=False), client=object())
        with patch.object(config, 'SANDBOX_ENABLED', False):
            with self.assertRaises(sandbox.SandboxUnavailable):
                adapter.submit('job-123', snapshot_digest='0' * 64)
        with patch.object(config, 'SANDBOX_ENABLED', True):
            with self.assertRaises(sandbox.SandboxUnavailable):
                adapter.submit('job-123', snapshot_digest='0' * 64)

    def test_unavailable_client_never_falls_back_to_local_processes(self):
        adapter = sandbox.KubernetesSandbox(conf=conf(), client=None)
        with patch.object(config, 'SANDBOX_ENABLED', True):
            with self.assertRaises(sandbox.SandboxUnavailable):
                adapter.submit('job-123', snapshot_digest='0' * 64, instruction='rm -rf /')


if __name__ == '__main__':
    unittest.main()
