"""Local Vercel CLI integration with reviewed manifests and one-use approvals."""
from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, time, uuid
from pathlib import Path
from . import execution, database

TTL = 600
APPROVALS = {}
DEPLOYMENTS = {}
EXCLUDED_DIRS = {'.git', '.vercel', 'node_modules', '.venv', 'venv', '__pycache__', 'dist', 'build', 'coverage', '.pytest_cache', '.cache', '.local', '.data', 'data', 'local-data', '.ssh', 'credentials', 'certs', 'tmp', 'temp', '.next', '.turbo'}
EXCLUDED_NAMES = {'.env', '.npmrc', '.pypirc', '.netrc', '.DS_Store', 'id_rsa', 'id_ed25519', 'credentials.json', 'secrets.json'}
SECRET_RULES = [r'-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----', r'\bAKIA[0-9A-Z]{16}\b', r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b', r'(?i)\b(?:api[_-]?key|client[_-]?secret|access[_-]?token|password|secret)\s*[=:]\s*["\']?[A-Za-z0-9_./+=:-]{8,}']
class VercelError(ValueError): pass

def _project():
    try: _, root = execution._project(execution.active_project_id())
    except Exception as e: raise VercelError('Select an active registered project first.') from e
    if not root.is_dir() or not root.is_absolute(): raise VercelError('Registered project path is unsafe.')
    return root

def _cli(): return shutil.which('vercel')
def _run(args, cwd, timeout=30):
    cli = _cli()
    if not cli: raise VercelError('Vercel CLI is not installed on the backend PATH.')
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': os.environ.get('HOME', str(Path.home())), 'LANG': os.environ.get('LANG', 'C.UTF-8'), 'TMPDIR': os.environ.get('TMPDIR', '/tmp')}
    for key in ('VERCEL_TOKEN', 'VERCEL_ORG_ID', 'VERCEL_PROJECT_ID', 'XDG_CONFIG_HOME'):
        if os.environ.get(key): env[key] = os.environ[key]
    try: p = subprocess.run([cli, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e: raise VercelError('Vercel command timed out.') from e
    except OSError as e: raise VercelError('Vercel command could not start.') from e
    out = _redact((p.stdout or '') + '\n' + (p.stderr or ''))[-12000:]
    return p.returncode, out

def _redact(text):
    """Best-effort structured scrubbing. Fail closed if transformation fails."""
    try:
        text = str(text)
        text = re.sub(r'(?is)(-----BEGIN [^-]*PRIVATE KEY-----).*?(-----END [^-]*PRIVATE KEY-----)', r'\1[REDACTED PRIVATE KEY]\2', text)
        text = re.sub(r'(?im)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+', r'\1[REDACTED]', text)
        text = re.sub(r'(?im)(?:VERCEL_TOKEN|token|api[_-]?key|client[_-]?secret|access[_-]?token|password|secret|aws_secret_access_key|private_key)\s*[:=]\s*["\']?[^\s,;"\']+', '[REDACTED]', text)
        text = re.sub(r'(?i)\bBearer\s+[^\s,;]+', 'Bearer [REDACTED]', text)
        text = re.sub(r'\bAKIA[0-9A-Z]{16}\b|\b(?:gh[pousr]_[A-Za-z0-9_-]{8,}|github_pat_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|vcp_[A-Za-z0-9_-]{8,})\b|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b', '[REDACTED]', text)
        text = re.sub(r'(?m)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)', '[REDACTED PRIVATE KEY]', text, flags=re.S)
        return text
    except Exception as exc:
        raise VercelError('Sensitive command output could not be safely redacted.') from exc

def _link(root):
    for folder in (root / 'frontend', root):
        f = folder / '.vercel' / 'project.json'
        try:
            if f.is_symlink(): continue
            data = json.loads(f.read_text())
            pid, org = data.get('projectId'), data.get('orgId')
            if isinstance(pid, str) and isinstance(org, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', org):
                return root / 'frontend', {'project_id': pid, 'team_id': org, 'project_name': _redact(data.get('projectName') or 'Linked Vercel project')[:100]}
        except (OSError, ValueError, TypeError): pass
    return root / 'frontend', None

def status():
    root = _project(); exe = _cli(); link_dir, link = _link(root)
    version = None; auth = False; auth_message = 'Vercel CLI is missing.'
    if exe:
        code, out = _run(['--version'], root, 10); version = out.strip()[:80] if code == 0 else None
        code, _ = _run(['whoami'], root, 15); auth = code == 0
        auth_message = 'Authenticated; credentials remain backend-side.' if auth else 'Not authenticated. Sign in with Vercel CLI in Termux.'
    return {'available': bool(exe), 'version': version, 'authenticated': auth, 'auth_message': auth_message, 'linked': bool(link), 'project': link, 'deployment_directory': str(link_dir.relative_to(root)) if link_dir.is_relative_to(root) else '.', 'root': str(root)}

def _scan(root):
    deploy_dir, link = _link(root)
    try: deploy_dir.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError): raise VercelError('Deployment root escapes the registered project.')
    if deploy_dir.is_symlink(): raise VercelError('Deployment root cannot be a symlink.')
    if not deploy_dir.is_dir(): raise VercelError('The frontend deployment directory is missing.')
    cfg = deploy_dir / 'vercel.json'; config = None
    if cfg.is_symlink(): raise VercelError('vercel.json cannot be a symlink.')
    if cfg.exists():
        try: config = json.loads(cfg.read_text())
        except (OSError, ValueError): raise VercelError('vercel.json is not valid JSON.')
    included=[]; excluded=[]; digest=hashlib.sha256(); findings=[]
    for current, dirs, files in os.walk(deploy_dir, followlinks=False):
        base=Path(current)
        for name in list(dirs):
            p=base/name; rel=p.relative_to(root).as_posix()
            if name in EXCLUDED_DIRS or p.is_symlink(): dirs.remove(name); excluded.append({'path':rel,'reason':'excluded directory or symlink'} )
        for name in files:
            p=base/name; rel=p.relative_to(root).as_posix()
            reason = None
            if p.is_symlink(): reason='symlink'
            elif name in EXCLUDED_NAMES or name.startswith(('.env', '.git', '.idea', '.vscode')) or name.lower().startswith(('credentials.', 'secrets.', 'id_rsa', 'id_ed25519')): reason='environment or credential file'
            elif p.suffix.lower() in {'.sqlite','.sqlite3','.db','.pem','.key','.p12','.pfx'}: reason='database or private key'
            if reason: excluded.append({'path':rel,'reason':reason}); continue
            try: data=p.read_bytes()
            except OSError: excluded.append({'path':rel,'reason':'unreadable'}); continue
            if b'\0' not in data:
                text=data.decode('utf-8','replace')
                for line_no,line in enumerate(text.splitlines(),1):
                    if any(re.search(pattern,line) for pattern in SECRET_RULES): findings.append({'path':rel,'line':line_no,'type':'possible secret'})
            included.append({'path':rel,'size':len(data),'sha256':hashlib.sha256(data).hexdigest()})
    included.sort(key=lambda x:x['path']); excluded.sort(key=lambda x:x['path'])
    project_link_file = (root / 'frontend' / '.vercel' / 'project.json')
    if not project_link_file.is_file(): project_link_file = root / '.vercel' / 'project.json'
    project_link_hash = hashlib.sha256(project_link_file.read_bytes()).hexdigest() if project_link_file.is_file() and not project_link_file.is_symlink() else None
    project_link_location = project_link_file.relative_to(root).as_posix() if project_link_hash else None
    boundary = {'root': str(deploy_dir.resolve()), 'project': link, 'project_link_location': project_link_location, 'project_link_sha256': project_link_hash, 'config': config, 'vercel_config_sha256': hashlib.sha256(cfg.read_bytes()).hexdigest() if cfg.is_file() else None, 'included': included, 'excluded': excluded}
    digest.update(json.dumps(boundary,sort_keys=True,separators=(',',':')).encode())
    git = subprocess.run(['git','rev-parse','HEAD'],cwd=root,capture_output=True,text=True,timeout=5,check=False)
    revision = git.stdout.strip() if git.returncode == 0 else 'unversioned'
    source = hashlib.sha256((revision+digest.hexdigest()).encode()).hexdigest()
    package={}
    try: package=json.loads((deploy_dir/'package.json').read_text())
    except (OSError,ValueError): pass
    framework = 'Vite (static frontend)' if package.get('scripts',{}).get('build') and (deploy_dir/'vite.config.ts').exists() else 'Unknown'
    return {'deployment_directory':str(deploy_dir.relative_to(root)),'project':link,'framework':framework,'build_command':package.get('scripts',{}).get('build'),'output_directory':'dist' if framework.startswith('Vite') else None,'config':config,'included':included,'excluded':excluded,'secret_findings':findings,'source_revision':revision,'source_digest':source,'target':'preview','architecture_note':'This Vercel target contains only the React/Vite frontend. FastAPI is not included or served by this deployment; configure a separately hosted FastAPI service and frontend API URL, or add a reviewed Vercel Python Functions adapter before expecting backend routes to work.'}

def _assert_fresh(pre):
    now=_scan(_project())
    if now['source_digest'] != pre['source_digest'] or now['project'] != pre['project'] or now['target'] != pre['target']:
        raise VercelError('Source, manifest, linked project, or target changed after review. Run preflight again.')
    return now

def preflight():
    root=_project(); state=status(); result=_scan(root)
    cli_ok=state['available'] and state['authenticated'] and state['linked']
    build={'name':'Vite production build','passed':False,'output':'Build not run because Vercel is unavailable, unauthenticated, or project is unlinked.'}
    if result['build_command'] and cli_ok:
        
        try:
            env={'PATH':os.environ.get('PATH',''),'HOME':os.environ.get('HOME',str(Path.home())),'LANG':os.environ.get('LANG','C.UTF-8'),'TMPDIR':os.environ.get('TMPDIR','/tmp')}
            p=subprocess.run(['npm','run','build'],cwd=root/'frontend',env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=300,check=False)
            code,out=p.returncode,_redact((p.stdout or '')+'\n'+(p.stderr or ''))[-8000:]
        except (OSError,subprocess.TimeoutExpired) as e: code,out=1,f'Build could not complete: {type(e).__name__}.'
        build={'name':'Vite production build','passed':code==0,'output':out}
    result['checks']=[build]; result['can_deploy']=bool(cli_ok and build['passed'] and not result['secret_findings'] and result['project'])
    result['status']=state
    return result

def preview_review():
    pre=preflight()
    if not pre['can_deploy']: raise VercelError('Preflight failed; deployment approval is unavailable.')
    token=uuid.uuid4().hex
    APPROVALS[token]={'kind':'preview','time':time.monotonic(),'source':pre['source_digest'],'project':pre['project'],'target':'preview','directory':pre['deployment_directory'],'root':str(_project().resolve())}
    pre['approval']=token; pre['expires_in_seconds']=TTL
    return pre

def _consume(token, kind):
    item=APPROVALS.pop(token or '',None)
    if not item or item['kind'] != kind or item.get('target') != ('production' if kind == 'production' else 'preview') or time.monotonic()-item['time'] > TTL: raise VercelError('A current, unused approval is required; approvals expire after 10 minutes.')
    current=_assert_fresh(_scan(_project()))
    if current['source_digest'] != item['source'] or current['project'] != item['project'] or current['deployment_directory'] != item['directory'] or str(_project().resolve()) != item.get('root'):
        raise VercelError('Reviewed source, project, or target changed after approval.')
    return item

def _load_deployments():
    try:
        with database.connect() as db: rows=db.execute('SELECT * FROM vercel_deployments ORDER BY created_at DESC').fetchall()
        for row in rows:
            try: project=json.loads(row['project_json']); meta=json.loads(row['metadata_json'])
            except (ValueError, TypeError): continue
            item={'id':row['id'],'environment':row['target'],'target':row['target'],'url':row['url'],'status':row['status'],'created_at':row['created_at'],'updated_at':row['updated_at'],'project':project,'source':row['source_digest'],'preview_id':row['preview_id'],'inspection_error':row['inspection_error'],**meta}
            if item.get('url'): DEPLOYMENTS[item['url']]=item
    except Exception: return

def _save_deployment(item):
    try:
        metadata={k:v for k,v in item.items() if k not in {'id','project','environment','target','source','preview_id','status','url','created_at','updated_at','inspection_error','output'}}
        with database.connect() as db:
            db.execute("INSERT INTO vercel_deployments(id,project_json,target,source_digest,preview_id,status,url,created_at,updated_at,inspection_error,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET project_json=excluded.project_json,target=excluded.target,source_digest=excluded.source_digest,preview_id=excluded.preview_id,status=excluded.status,url=excluded.url,updated_at=excluded.updated_at,inspection_error=excluded.inspection_error,metadata_json=excluded.metadata_json", (item['id'],json.dumps(item['project'],sort_keys=True),item['environment'],item.get('source') or '',item.get('preview_id'),item['status'],item.get('url'),item['created_at'],item['updated_at'],item.get('inspection_error',''),json.dumps(metadata,sort_keys=True)))
    except Exception as exc: raise VercelError('Deployment history could not be saved safely.') from exc

def deployment_history():
    _load_deployments()
    return sorted(({k:v for k,v in x.items() if k!='output'} for x in DEPLOYMENTS.values()),key=lambda x:x['created_at'],reverse=True)

def _record(code,out,environment,project,source=None,revision=None,preview_id=None):
    if code: raise VercelError('Vercel deployment failed or was not confirmed. '+_redact(out[-1200:]))
    did=re.search(r'(dpl_[A-Za-z0-9]+)',out); urlmatch=re.search(r'https://[^\s]+',out); url=urlmatch.group(0).rstrip('.,') if urlmatch else None
    if not did or not url: raise VercelError('Vercel returned no deployment ID and URL; success is unconfirmed.')
    now=time.time(); item={'id':did.group(1),'environment':environment,'target':environment,'url':url,'status':'unknown','created_at':now,'updated_at':now,'project':project,'source':source,'source_revision':revision,'preview_id':preview_id,'verified':False}
    DEPLOYMENTS[url]=item; _save_deployment(item); return item

def _checked_directory(item, root):
    expected,_=_link(root)
    try:
        if not isinstance(item.get('directory'),str) or Path(item['directory']).is_absolute(): raise ValueError()
        candidate=(root/item['directory']).resolve(strict=True); candidate.relative_to(root.resolve(strict=True))
    except (OSError,RuntimeError,KeyError,TypeError,ValueError): raise VercelError('Approved deployment directory is unsafe.')
    if candidate != expected.resolve(strict=True) or not candidate.is_dir(): raise VercelError('Deployment path is outside the fixed frontend target.')
    return candidate

def deploy_preview(token, reviewed):
    if not reviewed: raise VercelError('Explicit preview upload approval is required.')
    item=_consume(token,'preview'); root=_project(); deploy_dir=_checked_directory(item,root); now=_assert_fresh(_scan(root))
    if now['source_digest']!=item['source'] or now['project']!=item['project']: raise VercelError('Preview approval is stale.')
    code,out=_run(['deploy'],deploy_dir,timeout=600)
    return _record(code,out,'preview',item['project'],item['source'],now['source_revision'])

def deployment_status(url):
    _load_deployments()
    if url not in DEPLOYMENTS: raise VercelError('Unknown deployment in persistent history.')
    state=DEPLOYMENTS[url]; root=_project(); deploy_dir=_checked_directory({'directory':_link(root)[0].relative_to(root).as_posix()},root)
    code,out=_run(['inspect',url,'--json'],deploy_dir,timeout=30); state['updated_at']=time.time()
    if code:
        state['inspection_error']=_redact(out[:2000]) or 'Vercel inspection failed.'; _save_deployment(state)
        return {k:v for k,v in state.items() if k!='output'}
    try:
        data=json.loads(_redact(out))
        if not isinstance(data,dict): raise ValueError()
        state['inspection_error']=''; state['status']=str(data.get('readyState') or data.get('state') or state['status']).lower()
        state['remote_id']=data.get('id'); state['remote_project_id']=data.get('projectId'); state['remote_target']=data.get('target')
        meta=data.get('meta') or {}; git=data.get('gitSource') or {}
        state['remote_source_revision']=meta.get('githubCommitSha') or meta.get('gitCommitSha') or git.get('sha')
    except (ValueError,TypeError,AttributeError): state['inspection_error']='Vercel inspection response was not valid deployment JSON.'
    _save_deployment(state); return {k:v for k,v in state.items() if k!='output'}

def logs(url):
    _load_deployments()
    if url not in DEPLOYMENTS: raise VercelError('Unknown deployment in persistent history.')
    root=_project(); code,out=_run(['logs',url],_checked_directory({'directory':_link(root)[0].relative_to(root).as_posix()},root),timeout=30)
    return {'logs':_redact(out[-10000:]),'ok':code==0}

def verify_preview(url):
    result=deployment_status(url); state=DEPLOYMENTS[url]; project=state.get('project') or {}
    if (state.get('environment')!='preview' or state.get('status')!='ready' or not state.get('id') or state.get('inspection_error') or state.get('remote_id')!=state.get('id') or state.get('remote_project_id')!=project.get('project_id') or state.get('remote_target') not in {'preview','PREVIEW'} or state.get('remote_source_revision')!=state.get('source_revision') or not state.get('source')):
        state['verified']=False; _save_deployment(state)
        raise VercelError('Preview deployment ID, project, target, or reviewed source revision did not match Vercel inspection.')
    state['verified']=True; state['verified_at']=time.time(); _save_deployment(state)
    return {**result,'verified':True}

def production_review(url):
    _load_deployments(); preview=DEPLOYMENTS.get(url)
    if not preview or preview.get('environment')!='preview' or not preview.get('verified') or not preview.get('id'): raise VercelError('A verified READY preview for the reviewed project and source is required.')
    remote=deployment_status(url); preview=DEPLOYMENTS[url]
    if not preview.get('verified') or preview.get('inspection_error') or remote.get('status')!='ready' or preview.get('remote_id')!=preview.get('id') or preview.get('remote_project_id')!=preview['project'].get('project_id') or preview.get('remote_source_revision')!=preview.get('source_revision') or preview.get('remote_target') not in {'preview','PREVIEW'}: raise VercelError('Preview verification is stale; inspect and verify it again.')
    pre=preflight()
    if not pre['can_deploy'] or pre['project']!=preview['project'] or pre['source_digest']!=preview.get('source'): raise VercelError('Production preflight does not match the verified preview.')
    token=uuid.uuid4().hex
    APPROVALS[token]={'kind':'production','time':time.monotonic(),'source':pre['source_digest'],'project':pre['project'],'target':'production','directory':pre['deployment_directory'],'root':str(_project().resolve()),'preview':url,'preview_id':preview['id'],'preview_source':preview.get('source'),'preview_revision':preview.get('source_revision'),'preview_target':preview.get('target'),'preview_project':preview.get('project')}
    pre['target']='production'; pre['preview_url']=url; pre['preview_id']=preview['id']; pre['approval']=token; pre['expires_in_seconds']=TTL; return pre

def deploy_production(token, reviewed):
    if not reviewed: raise VercelError('Explicit production upload approval is required.')
    item=_consume(token,'production'); root=_project(); deploy_dir=_checked_directory(item,root); preview=DEPLOYMENTS.get(item['preview'])
    if not preview or not preview.get('verified') or preview.get('id')!=item.get('preview_id') or preview.get('project')!=item.get('preview_project') or preview.get('source')!=item.get('preview_source') or preview.get('target')!=item.get('preview_target'): raise VercelError('Verified preview approval is stale or no longer matches.')
    remote=deployment_status(item['preview']); preview=DEPLOYMENTS[item['preview']]
    if preview.get('inspection_error') or remote.get('status')!='ready' or preview.get('remote_id')!=item.get('preview_id') or preview.get('remote_project_id')!=item['project'].get('project_id') or preview.get('remote_source_revision')!=item.get('preview_revision') or preview.get('remote_target') not in {'preview','PREVIEW'}: raise VercelError('Preview deployment changed or no longer matches its approval.')
    current=_assert_fresh(_scan(root))
    if current['source_digest']!=item['source'] or current['project']!=item['project'] or current['target']!='preview': raise VercelError('Production approval is stale.')
    code,out=_run(['deploy','--prod'],deploy_dir,timeout=600)
    return _record(code,out,'production',item['project'],item['source'],current['source_revision'],item['preview_id'])
