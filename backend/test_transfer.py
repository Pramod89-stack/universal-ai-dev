"""Focused security tests for bounded snapshots, diffs, and transfer tokens."""
import io
import json
import time
import unittest
import zipfile
from unittest.mock import patch

from app import config, transfer


class SnapshotTests(unittest.TestCase):
    def test_snapshot_round_trip_is_deterministic_and_digest_verified(self):
        files = [('src/b.txt', b'two'), ('a.txt', b'one')]
        archive, meta = transfer.build_archive(files)
        again, meta2 = transfer.build_archive(reversed(files))
        self.assertEqual(archive, again)
        self.assertEqual(meta['manifest_digest'], meta2['manifest_digest'])
        parsed = transfer.read_archive(archive, expected_manifest_digest=meta['manifest_digest'])
        self.assertEqual(dict(parsed['files']), dict(files))
        with self.assertRaisesRegex(transfer.TransferError, 'does not match'):
            transfer.read_archive(archive, expected_manifest_digest='0' * 64)

    def test_path_validation_rejects_traversal_absolute_backslash_nul_and_git(self):
        bad = ['../x', '/etc/passwd', 'a\\b', 'a\x00b', '.git/config', 'a/../b', 'a//b', 'C:/x']
        for path in bad:
            with self.assertRaises(transfer.TransferError, msg=path):
                transfer.build_archive([(path, b'x')])

    def test_symlink_and_special_zip_members_are_rejected(self):
        manifest = {'format': transfer.SNAPSHOT_FORMAT,
                    'files': [{'path': 'link', 'sha256': transfer._sha256(b'x'), 'size': 1}]}
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('manifest.json', transfer._canonical(manifest))
            info = zipfile.ZipInfo('files/link')
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, b'x')
        with self.assertRaisesRegex(transfer.TransferError, 'Symlink'):
            transfer.read_archive(payload.getvalue())

    def test_unexpected_or_duplicate_members_are_rejected(self):
        archive, _ = transfer.build_archive([('a.txt', b'a')])
        with zipfile.ZipFile(io.BytesIO(archive)) as original:
            manifest = original.read('manifest.json')
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, 'w') as evil:
                evil.writestr('manifest.json', manifest)
                evil.writestr('files/a.txt', b'a')
                evil.writestr('files/extra.txt', b'x')
        with self.assertRaisesRegex(transfer.TransferError, 'Unexpected'):
            transfer.read_archive(payload.getvalue())

    def test_file_count_and_size_limits(self):
        with patch.object(transfer, 'MAX_FILES', 2):
            with self.assertRaisesRegex(transfer.TransferError, 'file count'):
                transfer.build_archive([('a', b'a'), ('b', b'b'), ('c', b'c')])
        with patch.object(transfer, 'MAX_TOTAL_BYTES', 4):
            with self.assertRaisesRegex(transfer.TransferError, 'total size'):
                transfer.build_archive([('a', b'123'), ('b', b'456')])

    def test_oversized_manifest_is_rejected_before_decompression(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', b' ' * 2_100_000)
        with self.assertRaisesRegex(transfer.TransferError, 'manifest is too large'):
            transfer.read_archive(payload.getvalue())

    def test_manifest_digest_mismatch_is_rejected(self):
        archive, _ = transfer.build_archive([('a.txt', b'a')])
        with zipfile.ZipFile(io.BytesIO(archive)) as original:
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, 'w') as evil:
                manifest = json.loads(original.read('manifest.json'))
                manifest['files'][0]['sha256'] = '0' * 64
                evil.writestr('manifest.json', transfer._canonical(manifest))
                evil.writestr('files/a.txt', b'a')
        with self.assertRaisesRegex(transfer.TransferError, 'digest'):
            transfer.read_archive(payload.getvalue())


class DiffTests(unittest.TestCase):
    def test_added_modified_deleted_are_bounded_and_digested(self):
        base = [('keep.txt', b'keep'), ('mod.txt', b'old'), ('gone.txt', b'gone')]
        result = [('keep.txt', b'keep'), ('mod.txt', b'new'), ('added.txt', b'add')]
        diff = transfer.build_diff(base, result)
        self.assertEqual([item['status'] for item in diff['changes']], ['added', 'deleted', 'modified'])
        self.assertEqual(diff['digest'], transfer.diff_digest(diff['changes']))
        changes = transfer.decode_diff(diff)
        self.assertTrue(all('content_base64' not in item for item in changes if item['status'] == 'deleted'))
        self.assertEqual(len(changes), 3)

    def test_tampered_diff_digest_is_rejected(self):
        diff = transfer.build_diff([('a', b'old')], [('a', b'new')])
        diff['changes'][0]['after_sha256'] = '0' * 64
        with self.assertRaisesRegex(transfer.TransferError, 'digest'):
            transfer.decode_diff(diff)

    def test_duplicate_diff_paths_are_rejected(self):
        with self.assertRaisesRegex(transfer.TransferError, 'Duplicate'):
            transfer.build_diff([('a', b'1'), ('a', b'2')], [('a', b'3')])


class TransferTokenTests(unittest.TestCase):
    def setUp(self):
        self.secret = patch.object(config, 'TRANSFER_SECRET', 'x' * 48)
        self.secret.start()
        self.addCleanup(self.secret.stop)

    def test_token_is_scoped_to_job_worker_generation_and_direction(self):
        token = transfer.issue_token('job-1', 'worker-1', 3, 'download', ttl=30)
        self.assertEqual(transfer.verify_token(token, job_id='job-1', worker_id='worker-1',
                                               generation=3, direction='download')['max_bytes'],
                         transfer.MAX_ARCHIVE_BYTES)
        for kwargs in (
            dict(job_id='job-2', worker_id='worker-1', generation=3, direction='download'),
            dict(job_id='job-1', worker_id='worker-2', generation=3, direction='download'),
            dict(job_id='job-1', worker_id='worker-1', generation=4, direction='download'),
            dict(job_id='job-1', worker_id='worker-1', generation=3, direction='upload'),
        ):
            with self.assertRaises(transfer.TransferError):
                transfer.verify_token(token, **kwargs)

    def test_expiry_and_tampering_are_rejected(self):
        with patch('app.transfer.time.time', return_value=1000):
            token = transfer.issue_token('job-1', 'worker-1', 1, 'download', ttl=10)
            transfer.verify_token(token, job_id='job-1', worker_id='worker-1', generation=1, direction='download')
        with patch('app.transfer.time.time', return_value=2000):
            with self.assertRaisesRegex(transfer.TransferError, 'expired'):
                transfer.verify_token(token, job_id='job-1', worker_id='worker-1', generation=1, direction='download')
        encoded, signature = token.split('.')
        tampered = encoded + '.' + ('A' if signature[0] != 'A' else 'B') + signature[1:]
        with self.assertRaises(transfer.TransferError):
            transfer.verify_token(tampered, job_id='job-1', worker_id='worker-1', generation=1, direction='download')

    def test_missing_secret_fails_closed(self):
        with patch.object(config, 'TRANSFER_SECRET', ''):
            with self.assertRaises(transfer.TransferError):
                transfer.issue_token('job-1', 'worker-1', 1, 'download')

    def test_non_ascii_tokens_are_rejected_as_transfer_errors(self):
        token = transfer.issue_token('job-1', 'worker-1', 1, 'download')
        for value in ('é' + token, token + 'é', 'é'):
            with self.subTest(value=value[:4]):
                with self.assertRaisesRegex(transfer.TransferError, 'Invalid transfer authorization'):
                    transfer.verify_token(value, job_id='job-1', worker_id='worker-1',
                                          generation=1, direction='download')


if __name__ == '__main__':
    unittest.main()
