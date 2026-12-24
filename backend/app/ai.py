"""AI planning provider contracts and backend-only provider registry."""
from __future__ import annotations
import json, os, shutil, subprocess, tempfile, urllib.error, urllib.request
from dataclasses import dataclass
from typing import Protocol

PLAN_FIELDS = ('goal','assumptions','proposed_files','implementation_steps','risks','suggested_tests','provider','model')
MAX_PLAN_TEXT = 20000

def _codex_environment():
    # Match the task runner's narrow environment allowlist. Termux needs its
    # runtime loader variables to invoke the installed Codex CLI; unrelated
    # backend secrets must stay out of the child process.
    from pathlib import Path
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': os.environ.get('HOME', str(Path.home())),
           'LANG': os.environ.get('LANG', 'C.UTF-8'), 'TMPDIR': os.environ.get('TMPDIR', '/tmp')}
    for key in ('CODEX_HOME', 'XDG_CONFIG_HOME', 'TERM', 'PREFIX', 'LD_LIBRARY_PATH', 'LD_PRELOAD'):
        if os.environ.get(key): env[key] = os.environ[key]
    return env

class ProviderError(RuntimeError): pass

@dataclass(frozen=True)
class Capabilities:
    planning: bool = True
    execution: bool = False
    read_only: bool = True
    structured_output: bool = True

class UnconfiguredProvider:
    def plan(self, request, project_path=None):
        raise RuntimeError('No AI provider is configured. Configure a backend provider to enable planning.')

@dataclass(frozen=True)
class Plan:
    goal: str
    assumptions: list[str]
    proposed_files: list[str]
    implementation_steps: list[str]
    risks: list[str]
    suggested_tests: list[str]
    provider: str
    model: str
    def as_dict(self): return {field:getattr(self,field) for field in PLAN_FIELDS}

class AIProvider(Protocol):
    name: str
    model: str
    capabilities: Capabilities
    def plan(self, request: str, project_path: str | None = None) -> Plan: ...

def validate_plan(value, provider=None, model=None):
    if not isinstance(value,dict) or set(value)!=set(PLAN_FIELDS): raise ProviderError('Provider returned an invalid plan structure.')
    if not isinstance(value['goal'],str) or not value['goal'].strip() or len(value['goal'])>MAX_PLAN_TEXT: raise ProviderError('Provider returned an invalid plan goal.')
    for field in PLAN_FIELDS[1:6]:
        items=value[field]
        if not isinstance(items,list) or len(items)>100 or any(not isinstance(x,str) or not x.strip() or len(x)>MAX_PLAN_TEXT for x in items):
            raise ProviderError(f'Provider returned invalid {field}.')
    for field,expected in (('provider',provider),('model',model)):
        if not isinstance(value[field],str) or not value[field].strip() or len(value[field])>200: raise ProviderError(f'Provider returned an invalid {field}.')
        if expected and value[field]!=expected: raise ProviderError(f'Provider returned an unexpected {field}.')
    return Plan(**value)

def _prompt(request):
    return ('Create a read-only implementation plan. Do not modify files or execute commands. Return only a JSON object with exactly these fields: '
      'goal (string), assumptions (string array), proposed_files (string array), implementation_steps (string array), risks (string array), '
      'suggested_tests (string array), provider (string), model (string).\n'+request)

class CodexCLIProvider:
    name='codex_cli'
    capabilities=Capabilities()
    def __init__(self, executable, model='default', models=None): self.executable,self.model=executable,model; self.models=tuple(models or [model])
    def plan(self,request,project_path=None):
        args=[self.executable,'exec','--json','--sandbox','read-only','--skip-git-repo-check']
        if self.model and self.model!='default': args.extend(['--model',self.model])
        # Run outside the user workspace: read-only sandboxing still permits reads,
        # so this adapter intentionally receives no project files or secrets.
        args.append(_prompt(request+f'\nSet provider to "{self.name}" and model to "{self.model}".'))
        try:
            with tempfile.TemporaryDirectory(prefix='uad-plan-') as empty_dir:
                result=subprocess.run(args,input='',text=True,capture_output=True,timeout=180,check=False,cwd=empty_dir,
                  env=_codex_environment())
        except (OSError,subprocess.TimeoutExpired) as exc: raise ProviderError('Codex planning could not complete.') from exc
        if result.returncode: raise ProviderError('Codex planning failed. Check Codex sign-in and local CLI status.')
        answer=None
        for line in result.stdout.splitlines():
            try: event=json.loads(line)
            except json.JSONDecodeError: continue
            if event.get('type')=='item.completed' and event.get('item',{}).get('type')=='agent_message': answer=event['item'].get('text')
        if not answer: raise ProviderError('Codex did not return a plan.')
        try: data=json.loads(answer)
        except (TypeError,json.JSONDecodeError) as exc: raise ProviderError('Codex returned invalid plan data.') from exc
        return validate_plan(data,self.name,self.model)

class GeminiProvider:
    name='gemini'
    capabilities=Capabilities()
    def __init__(self,api_key,model,models=None): self._api_key,self.model=api_key,model; self.models=tuple(models or [model])
    def plan(self,request,project_path=None):
        schema={'type':'OBJECT','properties':{
          'goal':{'type':'STRING'},'assumptions':{'type':'ARRAY','items':{'type':'STRING'}},
          'proposed_files':{'type':'ARRAY','items':{'type':'STRING'}},'implementation_steps':{'type':'ARRAY','items':{'type':'STRING'}},
          'risks':{'type':'ARRAY','items':{'type':'STRING'}},'suggested_tests':{'type':'ARRAY','items':{'type':'STRING'}},
          'provider':{'type':'STRING'},'model':{'type':'STRING'}},'required':list(PLAN_FIELDS)}
        prompt=_prompt(request+f'\nSet provider to "{self.name}" and model to "{self.model}".')
        body=json.dumps({'contents':[{'parts':[{'text':prompt}]}],'generationConfig':{'responseMimeType':'application/json','responseSchema':schema}}).encode()
        url=f'https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent'
        req=urllib.request.Request(url,data=body,headers={'Content-Type':'application/json','x-goog-api-key':self._api_key},method='POST')
        try:
            with urllib.request.urlopen(req,timeout=30) as response:
                raw=response.read(1000001)
            if len(raw)>1000000: raise ProviderError('Gemini returned an oversized response.')
            payload=json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Do not expose Google's response body or request URL.
            if exc.code == 429: raise ProviderError('Gemini quota or rate limit reached.') from None
            if exc.code in (401,403): raise ProviderError('Gemini credentials are invalid or lack access to this model.') from None
            raise ProviderError(f'Gemini request failed with HTTP {exc.code}.') from None
        except (OSError,urllib.error.URLError,TimeoutError): raise ProviderError('Gemini network request failed or timed out.') from None
        except json.JSONDecodeError: raise ProviderError('Gemini returned an invalid response.') from None
        try: data=json.loads(payload['candidates'][0]['content']['parts'][0]['text'])
        except (KeyError,IndexError,TypeError,json.JSONDecodeError) as exc: raise ProviderError('Gemini returned invalid plan data.') from exc
        return validate_plan(data,self.name,self.model)

class ProviderRegistry:
    def __init__(self): self._providers={}
    def register(self,provider): self._providers[provider.name]=provider
    def get(self,name):
        if name not in self._providers: raise ProviderError('Requested planning provider is unavailable or not configured.')
        return self._providers[name]
    def status(self):
        return [{'name':name,'available':True,'model':p.model,'models':list(getattr(p,'models',[p.model])),'capabilities':p.capabilities.__dict__} for name,p in self._providers.items()]

def configured_registry():
    registry=ProviderRegistry()
    if os.environ.get('UAD_CODEX_PLANNING_ENABLED','').lower()=='true':
        exe=shutil.which('codex')
        # The CLI must be signed in before it is offered as an available
        # planner. A configured executable alone is not a usable provider.
        if exe and codex_cli_status(exe)['authenticated']:
            model=os.environ.get('UAD_CODEX_MODEL','default')
            models=list(dict.fromkeys([x.strip() for x in os.environ.get('UAD_CODEX_MODELS',model).split(',') if x.strip()]))
            if model not in models: models.insert(0,model)
            registry.register(CodexCLIProvider(exe,model,models))
    if os.environ.get('UAD_GEMINI_ENABLED','').lower()=='true':
        key=os.environ.get('GEMINI_API_KEY','').strip()
        if len(key)>=20 and key.lower() not in ('your_api_key_here','replace_me'):
            model=os.environ.get('UAD_GEMINI_MODEL','gemini-2.5-flash')
            models=list(dict.fromkeys([x.strip() for x in os.environ.get('UAD_GEMINI_MODELS',model).split(',') if x.strip()]))
            if model not in models: models.insert(0,model)
            registry.register(GeminiProvider(key,model,models))
    return registry


def codex_cli_status(executable=None):
    """Check executable and local sign-in with the documented Codex CLI status command."""
    exe=executable or shutil.which('codex')
    if not exe: return {'installed':False,'authenticated':False,'available':False,'model':None,'capabilities':Capabilities().__dict__}
    try:
        result=subprocess.run([exe,'login','status'],capture_output=True,text=True,timeout=5,
          env=_codex_environment())
        authenticated=result.returncode==0
    except (OSError,subprocess.TimeoutExpired): authenticated=False
    return {'installed':True,'authenticated':authenticated,'available':authenticated,
      'model':os.environ.get('UAD_CODEX_MODEL','default') if authenticated else None,'capabilities':Capabilities().__dict__}
