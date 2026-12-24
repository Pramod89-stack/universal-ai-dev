"""Planning provider and API tests use mocks only; no credentials or network calls."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        from app import database
        self.database=database
        self.old=database.DB_PATH
        database.DB_PATH=Path(self.tmp.name)/'db.sqlite3'
        database.initialize()
    def tearDown(self):
        self.database.DB_PATH=self.old
        self.tmp.cleanup()
    def test_plan_contract_rejects_missing_fields_and_bad_lists(self):
        from app.ai import PLAN_FIELDS, ProviderError, validate_plan
        data={k:('mock' if k=='provider' else 'mock-model' if k=='model' else 'test' if k=='goal' else []) for k in PLAN_FIELDS}
        self.assertEqual(validate_plan(data,'mock','mock-model').provider,'mock')
        del data['risks']
        with self.assertRaises(ProviderError): validate_plan(data)
        data={k:('mock' if k=='provider' else 'mock-model' if k=='model' else 'test' if k=='goal' else []) for k in PLAN_FIELDS}
        data['suggested_tests']=['']
        with self.assertRaises(ProviderError): validate_plan(data)
    def test_registry_requires_explicit_configuration_and_never_reports_key(self):
        from app.ai import configured_registry
        with patch.dict(os.environ,{'UAD_CODEX_PLANNING_ENABLED':'false','UAD_GEMINI_ENABLED':'true','GEMINI_API_KEY':'placeholder'},clear=True):
            self.assertEqual(configured_registry().status(),[])
        with patch.dict(os.environ,{'UAD_GEMINI_ENABLED':'true','GEMINI_API_KEY':'A'*32},clear=True):
            registry=configured_registry()
            self.assertEqual(registry.status()[0]['name'],'gemini')
            self.assertNotIn('A'*32,repr(registry.status()))
    def test_generated_plan_uses_mock_provider_and_persists(self):
        from app.workflows import create_workflow
        from app.ai import Plan, ProviderRegistry, Capabilities
        from app.api import planning
        class MockProvider:
            name='mock'; model='test-model'; capabilities=Capabilities()
            def plan(self,request,project_path=None):
                return Plan('Make a feature',[],['src/app.py'],['Implement it'],['Review behavior'],['Run unit tests'],'mock','test-model')
        registry=ProviderRegistry(); registry.register(MockProvider())
        workflow=create_workflow('Make a feature')
        with patch.object(planning,'configured_registry',return_value=registry):
            result=planning.generate_plan(workflow['id'],planning.PlanningInput(provider='mock',consent_to_provider=True))
        self.assertEqual(result['workflow']['status'],'planned')
        self.assertEqual(result['workflow']['plan']['provider'],'mock')
        self.assertEqual(result['workflow']['plan']['model'],'test-model')
    def test_bad_provider_response_is_not_stored(self):
        from app.workflows import create_workflow, get_workflow
        from app.ai import ProviderRegistry, ProviderError, Capabilities
        from app.api import planning
        class BadProvider:
            name='mock'; model='broken'; capabilities=Capabilities()
            def plan(self,request,project_path=None): raise ProviderError('invalid response')
        registry=ProviderRegistry(); registry.register(BadProvider())
        workflow=create_workflow('Request')
        with patch.object(planning,'configured_registry',return_value=registry):
            with self.assertRaises(Exception): planning.generate_plan(workflow['id'],planning.PlanningInput(provider='mock',consent_to_provider=True))
        self.assertIsNone(get_workflow(workflow['id'])['plan'])
        self.assertEqual(get_workflow(workflow['id'])['status'],'draft')
    def test_provider_api_status_has_no_secrets_and_describes_limitations(self):
        from app.api import planning
        with patch.dict(os.environ,{'UAD_GEMINI_ENABLED':'true','GEMINI_API_KEY':'X'*32},clear=True):
            result=planning.providers()
        self.assertIn('licensing',result['limitations']['chatgpt_plan_sharing'])
        self.assertNotIn('X'*32,repr(result))
        self.assertFalse(next(p for p in result['providers'] if p['name']=='codex_cli')['available'])
    def test_provider_api_reasons_distinguish_configuration_missing_cli_and_sign_in(self):
        from app.ai import ProviderRegistry
        from app.api import planning
        missing={'installed':False,'authenticated':False,'available':False,'model':None,'capabilities':{}}
        signed_out={'installed':True,'authenticated':False,'available':False,'model':None,'capabilities':{}}
        scenarios=(
            ({}, missing, 'disabled by configuration; set UAD_CODEX_PLANNING_ENABLED=true', 'disabled by configuration; set UAD_GEMINI_ENABLED=true'),
            ({'UAD_CODEX_PLANNING_ENABLED':'true','UAD_GEMINI_ENABLED':'true'}, missing, 'Codex CLI is not installed or not on PATH', 'GEMINI_API_KEY is missing'),
            ({'UAD_CODEX_PLANNING_ENABLED':'true','UAD_GEMINI_ENABLED':'true','GEMINI_API_KEY':'weak-key-value'}, signed_out, 'Codex CLI is not signed in; run codex login', 'GEMINI_API_KEY is too short or a placeholder'),
        )
        for env, codex, codex_reason, gemini_reason in scenarios:
            with self.subTest(env=tuple(env)), patch.dict(os.environ, env, clear=True), \
                 patch.object(planning,'configured_registry',return_value=ProviderRegistry()), \
                 patch.object(planning,'codex_cli_status',return_value=codex):
                entries=planning.providers()['providers']
            by_name={item['name']:item for item in entries}
            self.assertEqual(by_name['codex_cli']['reason'],codex_reason)
            self.assertEqual(by_name['gemini']['reason'],gemini_reason)
            self.assertEqual(by_name['codex_cli']['connection_status'],'unavailable')
            self.assertEqual(by_name['gemini']['connection_status'],'unavailable')
            self.assertNotIn('weak-key-value',repr(entries))

if __name__=='__main__': unittest.main()

class ProviderIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        from app import database
        self.database=database; self.old=database.DB_PATH
        database.DB_PATH=Path(self.tmp.name)/'provider-db.sqlite3'; database.initialize()
    def tearDown(self):
        self.database.DB_PATH=self.old; self.tmp.cleanup()

    def test_codex_authentication_status_uses_login_status_and_hides_output(self):
        from app.ai import codex_cli_status
        from unittest.mock import MagicMock
        with patch('app.ai.shutil.which', return_value='/fake/codex'), patch('app.ai.subprocess.run') as run:
            run.return_value=MagicMock(returncode=0,stdout='signed in as private@example.test',stderr='')
            status=codex_cli_status()
        self.assertTrue(status['available']); self.assertTrue(status['authenticated'])
        self.assertNotIn('private@example.test',repr(status))
        self.assertEqual(run.call_args.args[0],['/fake/codex','login','status'])

    def test_codex_environment_keeps_runtime_allowlist_and_drops_secrets(self):
        from app.ai import _codex_environment
        with patch.dict(os.environ, {'PATH':'/test/bin','HOME':'/test/home','LD_PRELOAD':'/test/runtime.so',
                                    'PREFIX':'/test/prefix','BACKEND_SECRET':'do-not-forward'}, clear=True):
            env=_codex_environment()
        self.assertEqual(env['LD_PRELOAD'],'/test/runtime.so')
        self.assertEqual(env['PREFIX'],'/test/prefix')
        self.assertNotIn('BACKEND_SECRET',env)

    def test_missing_cli_and_cli_failure_are_safe(self):
        from app.ai import codex_cli_status, CodexCLIProvider, ProviderError
        from unittest.mock import MagicMock
        with patch('app.ai.shutil.which',return_value=None):
            status=codex_cli_status()
        self.assertFalse(status['installed']); self.assertFalse(status['available'])
        with patch('app.ai.subprocess.run',return_value=MagicMock(returncode=1,stdout='',stderr='private diagnostic')):
            with self.assertRaisesRegex(ProviderError,'Check Codex sign-in') as raised:
                CodexCLIProvider('/fake/codex').plan('tiny prompt')
        self.assertNotIn('private diagnostic',str(raised.exception))

    def test_gemini_http_errors_are_sanitized_and_classified(self):
        import urllib.error
        from app.ai import GeminiProvider, ProviderError
        for code, phrase in ((429,'quota'),(401,'credentials')):
            provider=GeminiProvider('x'*32,'model')
            err=urllib.error.HTTPError('https://example.invalid?key=secret',code,'api_key=secret',{},None)
            with patch('app.ai.urllib.request.urlopen',side_effect=err):
                with self.assertRaises(ProviderError) as raised: provider.plan('hello')
            self.assertIn(phrase,str(raised.exception).lower()); self.assertNotIn('secret',str(raised.exception))

    def test_fallback_requires_explicit_consent_and_returns_used_provider(self):
        from app.workflows import create_workflow
        from app.ai import Plan, ProviderRegistry, Capabilities, ProviderError
        from app.api import planning
        class Primary:
            name='first'; model='m1'; capabilities=Capabilities()
            def plan(self,*args): raise ProviderError('quota')
        class Alternate:
            name='second'; model='m2'; capabilities=Capabilities()
            def plan(self,request,project_path=None): return Plan('goal',[],[],['step'],[],[],'second','m2')
        registry=ProviderRegistry(); registry.register(Primary()); registry.register(Alternate())
        w=create_workflow('hello')
        with patch.object(planning,'configured_registry',return_value=registry):
            with self.assertRaises(Exception): planning.generate_plan(w['id'],planning.PlanningInput(provider='first',fallback_provider='second',consent_to_provider=True))
            result=planning.generate_plan(w['id'],planning.PlanningInput(provider='first',fallback_provider='second',consent_to_provider=True,consent_to_fallback=True))
        self.assertEqual(result['provider_used'],'second')
        self.assertEqual(result['workflow']['plan']['provider'],'second')

    def test_fallback_disabled_never_sends_to_second_provider(self):
        from app.workflows import create_workflow
        from app.ai import ProviderRegistry, Capabilities, ProviderError
        from app.api import planning
        class Primary:
            name='first'; model='m'; capabilities=Capabilities()
            def plan(self,*args): raise ProviderError('offline')
        class Alternate:
            name='second'; model='m'; capabilities=Capabilities()
            def plan(self,*args): raise AssertionError('fallback called')
        registry=ProviderRegistry(); registry.register(Primary()); registry.register(Alternate())
        w=create_workflow('hello')
        with patch.object(planning,'configured_registry',return_value=registry):
            with self.assertRaises(Exception): planning.generate_plan(w['id'],planning.PlanningInput(provider='first',consent_to_provider=True))

    def test_gemini_network_failure_and_invalid_key_configuration(self):
        import urllib.error
        from app.ai import GeminiProvider, ProviderError, configured_registry
        with patch('app.ai.urllib.request.urlopen',side_effect=urllib.error.URLError('connection failed')):
            with self.assertRaisesRegex(ProviderError,'network'):
                GeminiProvider('x'*32,'model').plan('hello')
        with patch.dict(os.environ,{'UAD_GEMINI_ENABLED':'true','GEMINI_API_KEY':'short'},clear=True):
            self.assertEqual(configured_registry().status(),[])

    def test_provider_switching_uses_only_the_selected_provider(self):
        from app.workflows import create_workflow
        from app.ai import Plan, ProviderRegistry, Capabilities
        from app.api import planning
        calls=[]
        class P:
            capabilities=Capabilities()
            def __init__(self,name): self.name=name;self.model='model'
            def plan(self,*args):
                calls.append(self.name)
                return Plan('goal',[],[],['step'],[],[],self.name,self.model)
        registry=ProviderRegistry(); registry.register(P('codex_cli')); registry.register(P('gemini'))
        w=create_workflow('hello')
        with patch.object(planning,'configured_registry',return_value=registry):
            result=planning.generate_plan(w['id'],planning.PlanningInput(provider='gemini',consent_to_provider=True))
        self.assertEqual(calls,['gemini']); self.assertEqual(result['provider_used'],'gemini')


    def test_model_selection_is_limited_to_backend_allowlist(self):
        from app.workflows import create_workflow
        from app.ai import ProviderRegistry, Capabilities
        from app.api import planning
        class P:
            name='mock';model='one';models=('one','two');capabilities=Capabilities()
            def plan(self,*args): raise AssertionError('unapproved model must not call provider')
        registry=ProviderRegistry();registry.register(P());w=create_workflow('hello')
        with patch.object(planning,'configured_registry',return_value=registry):
            with self.assertRaises(Exception): planning.generate_plan(w['id'],planning.PlanningInput(provider='mock',model='attacker-model',consent_to_provider=True))

    def test_plan_generation_does_not_approve_either_gate(self):
        from app.workflows import create_workflow
        from app.ai import Plan, ProviderRegistry, Capabilities
        from app.api import planning
        class P:
            name='mock';model='m';capabilities=Capabilities()
            def plan(self,*args): return Plan('goal',[],[],['step'],[],[],'mock','m')
        registry=ProviderRegistry();registry.register(P());w=create_workflow('hello')
        with patch.object(planning,'configured_registry',return_value=registry):
            result=planning.generate_plan(w['id'],planning.PlanningInput(provider='mock',consent_to_provider=True))
        self.assertEqual(result['workflow']['status'],'planned')
        self.assertIsNone(result['workflow']['plan_approved_at'])
        self.assertIsNone(result['workflow']['execution_approved_at'])
