"""Gemini provider verification. All HTTP behavior is mocked; no API calls are made."""
import json
import os
import socket
import tempfile
import unittest
import urllib.error
from io import BytesIO
from pathlib import Path
from unittest.mock import patch


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.body[:limit]


def plan_payload(provider='gemini', model='gemini-test'):
    return {
        'goal': 'Add a safe feature', 'assumptions': [], 'proposed_files': ['src/app.py'],
        'implementation_steps': ['Implement the feature'], 'risks': ['Review the result'],
        'suggested_tests': ['Run unit tests'], 'provider': provider, 'model': model,
    }


def api_payload(data):
    return json.dumps({'candidates': [{'content': {'parts': [{'text': json.dumps(data)}]}}]}).encode()


class GeminiProviderTests(unittest.TestCase):
    def provider(self, **kwargs):
        from app.ai import GeminiProvider
        return GeminiProvider('test-key-never-real-000000000000', kwargs.get('model', 'gemini-test'),
                              kwargs.get('models'))

    def test_request_auth_model_schema_timeout_and_successful_parse(self):
        from app.ai import PLAN_FIELDS
        response = FakeResponse(api_payload(plan_payload(model='gemini-other')))
        with patch('app.ai.urllib.request.urlopen', return_value=response) as open_url:
            result = self.provider(model='gemini-other', models=['gemini-test', 'gemini-other']).plan('Make a safe feature')
        req = open_url.call_args.args[0]
        self.assertEqual(req.full_url, 'https://generativelanguage.googleapis.com/v1beta/models/gemini-other:generateContent')
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.get_header('X-goog-api-key'), 'test-key-never-real-000000000000')
        self.assertEqual(req.get_header('Content-type'), 'application/json')
        body = json.loads(req.data)
        self.assertIn('Make a safe feature', body['contents'][0]['parts'][0]['text'])
        self.assertIn('gemini-other', body['contents'][0]['parts'][0]['text'])
        self.assertEqual(body['generationConfig']['responseMimeType'], 'application/json')
        self.assertEqual(body['generationConfig']['responseSchema']['required'], list(PLAN_FIELDS))
        self.assertEqual(open_url.call_args.kwargs['timeout'], 30)
        self.assertEqual(result.as_dict(), plan_payload(model='gemini-other'))

    def test_malformed_json_and_malformed_candidate_are_sanitized(self):
        from app.ai import ProviderError
        for response_body in (b'{bad json', b'{"candidates": []}', b'{"candidates":[{"content":{"parts":[{"text":"not json"}]}}]}'):
            with self.subTest(response_body=response_body), patch('app.ai.urllib.request.urlopen', return_value=FakeResponse(response_body)):
                with self.assertRaises(ProviderError) as raised:
                    self.provider().plan('request')
                self.assertNotIn('test-key', str(raised.exception))

    def test_invalid_plan_structure_is_rejected(self):
        from app.ai import ProviderError
        data = plan_payload()
        del data['risks']
        with patch('app.ai.urllib.request.urlopen', return_value=FakeResponse(api_payload(data))):
            with self.assertRaisesRegex(ProviderError, 'invalid plan'):
                self.provider().plan('request')

    def test_invalid_credentials_and_forbidden_access_are_sanitized(self):
        from app.ai import ProviderError
        for code in (401, 403):
            error = urllib.error.HTTPError('https://provider.invalid/?key=secret-value', code,
                                           'private secret-value response', {}, BytesIO(b'secret-value'))
            with self.subTest(code=code), patch('app.ai.urllib.request.urlopen', side_effect=error):
                with self.assertRaises(ProviderError) as raised:
                    self.provider().plan('request')
                self.assertIn('credentials', str(raised.exception))
                self.assertNotIn('secret-value', str(raised.exception))

    def test_quota_and_rate_limit_responses_are_sanitized(self):
        from app.ai import ProviderError
        for code in (429, 429):  # Gemini uses HTTP 429 for quota exhaustion and rate limiting.
            error = urllib.error.HTTPError('https://provider.invalid/?key=secret-value', code,
                                           'quota details secret-value', {}, BytesIO(b'secret-value'))
            with patch('app.ai.urllib.request.urlopen', side_effect=error):
                with self.assertRaises(ProviderError) as raised:
                    self.provider().plan('request')
                self.assertIn('quota or rate limit', str(raised.exception))
                self.assertNotIn('secret-value', str(raised.exception))

    def test_other_http_errors_do_not_expose_provider_body_or_url(self):
        from app.ai import ProviderError
        error = urllib.error.HTTPError('https://provider.invalid/?key=secret-value', 500,
                                       'private secret-value detail', {}, BytesIO(b'secret-value'))
        with patch('app.ai.urllib.request.urlopen', side_effect=error):
            with self.assertRaises(ProviderError) as raised:
                self.provider().plan('request')
        self.assertIn('HTTP 500', str(raised.exception))
        self.assertNotIn('secret-value', str(raised.exception))

    def test_network_errors_and_timeouts_are_sanitized(self):
        from app.ai import ProviderError
        failures = (urllib.error.URLError('private host detail'), socket.timeout('private timeout detail'), OSError('private socket detail'))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), patch('app.ai.urllib.request.urlopen', side_effect=failure):
                with self.assertRaisesRegex(ProviderError, 'network request failed or timed out') as raised:
                    self.provider().plan('request')
                self.assertNotIn('private', str(raised.exception))

    def test_missing_or_disabled_credentials_keep_gemini_unavailable(self):
        from app.ai import configured_registry
        scenarios = (
            {'UAD_GEMINI_ENABLED': 'true'},
            {'UAD_GEMINI_ENABLED': 'false', 'GEMINI_API_KEY': 'test-key-never-real-000000000000'},
            {'UAD_GEMINI_ENABLED': 'true', 'GEMINI_API_KEY': 'short'},
            {'UAD_GEMINI_ENABLED': 'true', 'GEMINI_API_KEY': ' ' * 32},
            {'UAD_GEMINI_ENABLED': 'true', 'GEMINI_API_KEY': 'replace_me'},
        )
        for env in scenarios:
            with self.subTest(env=tuple(env)), patch.dict(os.environ, env, clear=True):
                self.assertEqual(configured_registry().status(), [])

    def test_provider_api_never_returns_key_and_reports_default_fallback_off(self):
        from app.api import planning
        key = 'test-key-never-real-000000000000'
        with patch.dict(os.environ, {'UAD_GEMINI_ENABLED': 'true', 'GEMINI_API_KEY': key}, clear=True), \
             patch('app.ai.shutil.which', return_value=None):
            status = planning.providers()
        gemini = next(item for item in status['providers'] if item['name'] == 'gemini')
        self.assertTrue(gemini['available'])
        self.assertEqual(gemini['connection_status'], 'configured; not verified')
        self.assertFalse(status['fallback_enabled'])
        self.assertNotIn(key, repr(status))
        self.assertNotIn('api_key', repr(status).lower())

    def test_codex_planning_is_not_registered_without_verified_login(self):
        from app.ai import configured_registry
        with patch.dict(os.environ, {'UAD_CODEX_PLANNING_ENABLED': 'true'}, clear=True), \
             patch('app.ai.shutil.which', return_value='/usr/bin/codex'), \
             patch('app.ai.codex_cli_status', return_value={'authenticated': False}):
            self.assertEqual(configured_registry().status(), [])

    def test_local_context_is_bounded_and_filters_sensitive_files(self):
        from app.api.planning import _local_context
        root = Path(tempfile.mkdtemp())
        try:
            (root / 'src').mkdir()
            (root / 'src' / 'main.py').write_text('print("safe context")', encoding='utf-8')
            (root / '.env').write_text('API_KEY=never-send-this', encoding='utf-8')
            (root / 'credentials.json').write_text('{"token":"never-send-this"}', encoding='utf-8')
            (root / 'settings.py').write_text("api_key = 'also-never-send-this-value'", encoding='utf-8')
            context = _local_context(root)
            self.assertIn('src/main.py', context)
            self.assertIn('safe context', context)
            self.assertNotIn('never-send-this', context)
            self.assertNotIn('also-never-send-this-value', context)
            self.assertLessEqual(len(context.encode('utf-8')), 41000)
        finally:
            import shutil
            shutil.rmtree(root)


class GeminiWorkflowSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        from app import database
        self.database = database
        self.previous_db = database.DB_PATH
        database.DB_PATH = Path(self.tmp.name) / 'workflow.sqlite3'
        database.initialize()

    def tearDown(self):
        self.database.DB_PATH = self.previous_db
        self.tmp.cleanup()

    def test_gemini_selection_is_explicit_and_failure_does_not_approve_or_execute(self):
        from app.ai import Capabilities, Plan, ProviderError, ProviderRegistry
        from app.api import planning
        from app.workflows import create_workflow, get_workflow
        calls = []

        class Provider:
            name = 'gemini'
            model = 'gemini-test'
            capabilities = Capabilities()

            def plan(self, request, project_path=None):
                calls.append(request)
                raise ProviderError('Gemini quota or rate limit reached.')

        registry = ProviderRegistry()
        registry.register(Provider())
        workflow = create_workflow('safe request')
        with patch.object(planning, 'configured_registry', return_value=registry):
            with self.assertRaises(Exception):
                planning.generate_plan(workflow['id'], planning.PlanningInput(provider='gemini', consent_to_provider=True))
        current = get_workflow(workflow['id'])
        self.assertEqual(calls, ['safe request'])
        self.assertEqual(current['status'], 'draft')
        self.assertIsNone(current['plan'])
        self.assertIsNone(current['plan_approved_at'])
        self.assertIsNone(current['execution_approved_at'])
        self.assertEqual(current['tasks'], [])

    def test_codex_cli_and_gemini_are_distinct_provider_ids(self):
        from app.ai import Capabilities, Plan, ProviderRegistry
        from app.api import planning
        from app.workflows import create_workflow
        calls = []

        class Provider:
            capabilities = Capabilities()
            model = 'test-model'

            def __init__(self, name):
                self.name = name

            def plan(self, request, project_path=None):
                calls.append(self.name)
                return Plan('Goal', [], [], ['Step'], [], [], self.name, self.model)

        registry = ProviderRegistry()
        registry.register(Provider('codex_cli'))
        registry.register(Provider('gemini'))
        workflow = create_workflow('request')
        with patch.object(planning, 'configured_registry', return_value=registry):
            result = planning.generate_plan(workflow['id'], planning.PlanningInput(provider='gemini', consent_to_provider=True))
        self.assertEqual(calls, ['gemini'])
        self.assertEqual(result['provider_used'], 'gemini')
        self.assertEqual(result['workflow']['plan']['provider'], 'gemini')
