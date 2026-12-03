import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import auth, config, database


class HostedAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbpatch = patch.object(database, 'DB_PATH', Path(self.tmp.name) / 'auth.sqlite3')
        self.dbpatch.start()
        database.initialize()

    def tearDown(self):
        self.dbpatch.stop()
        self.tmp.cleanup()

    def test_password_hashing_owner_login_and_session(self):
        user_id, username = auth.provision_owner('sample_user', 'this is a long test password')
        _, _, issued = auth.login('sample_user', 'this is a long test password', 'ip-a')
        self.assertEqual(username, 'sample_user')
        token, csrf, _ = issued
        self.assertNotIn('this is a long test password', auth._password_hash('this is a long test password'))
        self.assertEqual(auth.identify(token)['id'], user_id)
        self.assertTrue(auth.csrf_valid(auth.identify(token), csrf))
        self.assertFalse(auth.csrf_valid(auth.identify(token), 'wrong'))
        self.assertEqual(auth.login('SAMPLE_USER', 'this is a long test password', 'ip-b')[0], user_id)
        with self.assertRaises(auth.AuthInvalid):
            auth.login('sample_user', 'incorrect password', 'ip-c')

    def test_owner_can_use_independent_sessions_and_logout_revokes_one(self):
        auth.provision_owner('device_owner', 'a sufficiently long password')
        first = auth.login('device_owner', 'a sufficiently long password', 'phone')[2][0]
        second = auth.login('device_owner', 'a sufficiently long password', 'desktop')[2][0]
        self.assertNotEqual(first, second)
        self.assertIsNotNone(auth.identify(first))
        self.assertIsNotNone(auth.identify(second))
        auth.revoke(first)
        self.assertIsNone(auth.identify(first))
        self.assertIsNotNone(auth.identify(second))

    def test_expired_session_is_rejected(self):
        user_id, _ = auth.provision_owner('expiry_user', 'another long test password')
        token = auth.login('expiry_user', 'another long test password', 'ip-a')[2][0]
        with database.connect() as db:
            db.execute("UPDATE sessions SET expires_at='2000-01-01T00:00:00+00:00' WHERE token_hash=?", (auth._digest(token),))
        self.assertIsNone(auth.identify(token))

    def test_auth_attempts_are_rate_limited(self):
        for _ in range(auth.RATE_LIMIT):
            with self.assertRaises(auth.AuthInvalid):
                auth.login('nobody', 'bad password', 'same-ip')
        with self.assertRaises(auth.AuthRateLimited):
            auth.login('nobody', 'bad password', 'same-ip')

    def test_owner_provisioning_is_one_time_and_password_protected(self):
        with self.assertRaises(auth.AuthInputError):
            auth.provision_owner('short', 'tiny')
        auth.provision_owner('chosen_name', 'a sufficiently long password')
        with self.assertRaises(auth.AuthInputError):
            auth.provision_owner('second_owner', 'another sufficiently long password')
        with self.assertRaises(auth.AuthInvalid):
            auth.login('not_the_owner', 'another sufficiently long password', 'ip')


class ProductionConfigTests(unittest.TestCase):
    def test_production_requires_non_loopback_and_https_exact_origin(self):
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'API_HOST', '127.0.0.1'), patch.object(config, 'FRONTEND_ORIGINS', ('https://app.example',)):
            with self.assertRaisesRegex(RuntimeError, 'UAD_HOST'):
                config.validate_production_config()
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'API_HOST', '0.0.0.0'), patch.object(config, 'FRONTEND_ORIGINS', ('*',)):
            with self.assertRaisesRegex(RuntimeError, 'CORS'):
                config.validate_production_config()
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'API_HOST', '0.0.0.0'), patch.object(config, 'FRONTEND_ORIGINS', ('http://app.example',)):
            with self.assertRaisesRegex(RuntimeError, 'HTTPS'):
                config.validate_production_config()

    def test_valid_production_configuration(self):
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'API_HOST', '0.0.0.0'), patch.object(config, 'FRONTEND_ORIGINS', ('https://app.example',)):
            config.validate_production_config()


class HostedBoundaryTests(unittest.TestCase):
    @staticmethod
    def request(path, method='GET', headers=(), cookies=None):
        from starlette.requests import Request
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": list(headers), "client": ("127.0.0.1", 1234), "server": ("test", 443)}
        req = Request(scope)
        req._cookies = cookies or {}
        return req

    def test_workspace_routes_stay_closed_even_to_authenticated_users(self):
        from fastapi.responses import JSONResponse
        from app.main import hosted_security_boundary
        called = []
        async def downstream(request):
            called.append(request.url.path)
            return JSONResponse({"ok": True})
        user = {"id": 1, "username": "one", "csrf_hash": auth._digest('csrf'), "csrf_token": 'csrf', "expires_at": '2099-01-01T00:00:00+00:00'}
        closed_routes = ['/api/projects', '/api/tasks', '/api/system/status', '/api/codex/status',
                         '/api/codex/tasks',
                         '/api/github/status', '/api/vercel/status']
        with patch.object(config, 'IS_PRODUCTION', True), patch('app.main.auth.identify', return_value=user):
            results = [asyncio.run(hosted_security_boundary(self.request(path), downstream)) for path in closed_routes]
            health = asyncio.run(hosted_security_boundary(self.request('/api/health'), downstream))
            workflow_list = asyncio.run(hosted_security_boundary(self.request('/api/v3/workflows'), downstream))
            provider_list = asyncio.run(hosted_security_boundary(self.request('/api/v3/providers'), downstream))
            approval_without_csrf = asyncio.run(hosted_security_boundary(self.request('/api/v3/workflows/1/approve-plan','POST',[(b'origin', b'https://app.example')]), downstream))
            register = asyncio.run(hosted_security_boundary(self.request('/api/auth/register', 'POST', [(b'origin', b'https://app.example')]), downstream))
        self.assertTrue(all(result.status_code == 503 for result in results))
        self.assertEqual(health.status_code, 200)
        self.assertEqual(workflow_list.status_code, 200)
        self.assertEqual(provider_list.status_code, 200)
        self.assertEqual(approval_without_csrf.status_code, 403)
        self.assertNotEqual(register.status_code, 200)
        self.assertEqual(called, ['/api/health', '/api/v3/workflows', '/api/v3/providers'])

    def test_cookie_authenticated_write_needs_csrf_and_allowed_origin(self):
        from fastapi.responses import JSONResponse
        from app.main import hosted_security_boundary
        user = {"id": 1, "username": "one", "csrf_hash": auth._digest('csrf'), "csrf_token": 'csrf', "expires_at": '2099-01-01T00:00:00+00:00'}
        async def downstream(request): return JSONResponse({"ok": True})
        headers = [(b'origin', b'https://app.example')]
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'FRONTEND_ORIGINS', ('https://app.example',)), patch('app.main.auth.identify', return_value=user):
            denied = asyncio.run(hosted_security_boundary(self.request('/api/auth/logout', 'POST', headers), downstream))
            allowed = asyncio.run(hosted_security_boundary(self.request('/api/auth/logout', 'POST', headers + [(b'x-csrf-token', b'csrf')]), downstream))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)

    def test_worker_queue_write_is_not_blocked_by_browser_origin_check(self):
        from fastapi.responses import JSONResponse
        from app.main import hosted_security_boundary
        called = []
        async def downstream(request):
            called.append(request.url.path)
            return JSONResponse({"ok": True})
        with patch.object(config, 'IS_PRODUCTION', True), patch.object(config, 'FRONTEND_ORIGINS', ('https://app.example',)):
            worker = asyncio.run(hosted_security_boundary(self.request('/api/internal/queue/claim', 'POST'), downstream))
            browser = asyncio.run(hosted_security_boundary(self.request('/api/v3/workflows/1/approve-plan', 'POST', [(b'origin', b'https://attacker.example')]), downstream))
        self.assertEqual(worker.status_code, 200)
        self.assertEqual(browser.status_code, 403)
        self.assertEqual(called, ['/api/internal/queue/claim'])


if __name__ == '__main__':
    unittest.main()

class HostedWorkerBoundaryTests(unittest.TestCase):
    def test_hosted_worker_is_explicitly_unavailable_and_limits_are_bounded(self):
        from app.hosted_worker import get_worker, JobLimits
        self.assertIsNone(get_worker())
        limits=JobLimits()
        self.assertFalse(limits.network_enabled)
        self.assertGreater(limits.cpu_cores,0)
        self.assertGreater(limits.memory_bytes,0)
        self.assertGreater(limits.disk_bytes,0)
        self.assertGreater(limits.process_count,0)
        self.assertLessEqual(limits.wall_seconds,900)

class ReadinessScopeTests(unittest.TestCase):
    def test_readiness_is_explicitly_limited_to_api_and_database(self):
        from app import main
        with patch('app.main.database_status', return_value={'available': True}):
            response = main.ready()
        self.assertEqual(response['ready'], True)
        self.assertEqual(response['scope'], 'api-and-database')
        self.assertEqual(response['hosted_execution'], 'disabled')
        self.assertEqual(response['project_storage'], 'local-filesystem-single-instance')

    def test_readiness_fails_when_database_is_unavailable(self):
        from app import main
        with patch('app.main.database_status', return_value={'available': False}):
            response = main.ready()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.body, b'{"ready":false,"database":"unavailable"}')
