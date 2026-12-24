"""Bounded Git integration with isolated commit index and single-use approvals."""
from __future__ import annotations
import hashlib,json,os,re,shutil,subprocess,tempfile,time,uuid
from pathlib import Path
from . import execution
TTL=600
APPROVALS={}
STAGED_BY_UI={}
RULES=[('private key',r'-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----'),('GitHub token',r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|gh_pat_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b'),('AWS key',r'\bAKIA[0-9A-Z]{16}\b'),('cloud token',r'\b(?:AIza[0-9A-Za-z_-]{30,}|sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b'),('authorization token',r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}'),('credential assignment',r'''(?i)\b(?:api[_-]?key|access[_-]?key|access[_-]?token|auth[_-]?token|token|credential|client[_-]?secret|aws[_-]?secret[_-]?access[_-]?key|secret[_-]?access[_-]?key|password|passwd|secret|private[_-]?key|database[_-]?url|db[_-]?password)\s*[=:]\s*["']?([^\s"',;]{6,})'''),('database URL',r'(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?)://[^\s:/]+:[^\s@]+@')]
SAFE=('your_','your-','example','changeme','change_me','placeholder','dummy','redacted','xxxx','<secret>','<token>')
class GitError(ValueError): pass
def _text(b):return b.decode('utf-8','replace')
def _run(args,cwd,timeout=15,env=None,check=True):
 try:r=subprocess.run(args,cwd=cwd,capture_output=True,timeout=timeout,env=env,check=False)
 except (OSError,subprocess.TimeoutExpired) as e:raise GitError(f'Command failed ({type(e).__name__}).') from e
 if check and r.returncode:
  raise GitError(f'Git command failed with status {r.returncode}.')
 return r
def _repo():
 try: _,p=execution._project(execution.active_project_id())
 except Exception as e: raise GitError('Select an active registered repository root first.') from e
 root=Path(_text(_run(['git','rev-parse','--show-toplevel'],p).stdout).strip()).resolve(strict=True)
 if not root.is_dir() or p!=root:raise GitError('Register the repository root itself to use Git publishing safely.')
 return root
def _ident(root):
 branch=_text(_run(['git','branch','--show-current'],root).stdout).strip() or '(detached HEAD)';remote=_text(_run(['git','remote','get-url','origin'],root,check=False).stdout).strip() or None
 remote_id=hashlib.sha256(remote.encode()).hexdigest() if remote else None
 if remote:remote=re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+:[^/@\s]+@',r'\1[redacted]@',remote)
 return {'root':str(root),'name':root.name,'branch':branch,'remote':remote,'remote_id':remote_id,'head':_text(_run(['git','rev-parse','HEAD'],root).stdout).strip()}
def _entries(root):
 chunks=_run(['git','status','--porcelain=v1','-z','--untracked-files=all','--renames'],root).stdout.split(b'\0');out=[];i=0
 while i<len(chunks) and chunks[i]:
  rec=chunks[i];i+=1
  if len(rec)<4:continue
  xy=rec[:2].decode('ascii','replace');path=_text(rec[3:]);orig=None
  if 'R' in xy or 'C' in xy:orig=_text(chunks[i]) if i<len(chunks) else None;i+=1
  state='untracked' if xy=='??' else 'renamed' if 'R' in xy else 'deleted' if 'D' in xy else 'added' if 'A' in xy else 'conflicted' if 'U' in xy else 'staged and modified' if xy[0]!=' ' and xy[1]!=' ' else 'staged' if xy[0]!=' ' else 'unstaged'
  out.append({'path':path,'original_path':orig,'xy':xy,'status':state,'staged':xy[0] not in (' ','?'),'unstaged':xy[1] not in (' ','?'),'dashboard_staged':path in STAGED_BY_UI.get(str(root),set()) or orig in STAGED_BY_UI.get(str(root),set())})
 return out
def _file(root,path):
 p=root/path
 try:
  parent=p.parent.resolve(strict=True)
  if root not in (parent,*parent.parents) or p.is_symlink() or not p.is_file():return None,False
  return p.read_bytes(),True
 except OSError:return None,False
def _redact_diff(value):
    safe=[];in_private_key=False
    for line in value.splitlines(keepends=True):
        prefix=line[:1] if line[:1] in ('+','-',' ') and not line.startswith('-----BEGIN ') and not line.startswith('-----END ') else ''
        body=line[1:] if prefix else line
        if in_private_key or re.search(r'-----BEGIN .*PRIVATE KEY-----',body):
            safe.append(prefix+'[REDACTED: private key material]\n')
            if '-----END ' in body and 'PRIVATE KEY-----' in body:in_private_key=False
            elif '-----BEGIN ' in body:in_private_key=True
            continue
        findings=scan_text(body)
        if findings:line=prefix+f"[REDACTED: likely {findings[0]['type']} at this line]\n"
        safe.append(line)
    return ''.join(safe)

def _diff(root,e):
 if e['status']=='untracked':
  data,ok=_file(root,e['path'])
  if not ok or data is None:return {'text':'[File could not be read safely.]','binary':False}
  if b'\0' in data:return {'text':f'[Binary file: {len(data)} bytes]','binary':True}
  return {'text':_redact_diff(''.join('+'+x for x in _text(data[:2000000]).splitlines(keepends=True)) or '+[empty file]\n'),'binary':False,'truncated':len(data)>2000000}
 data=_run(['git','--literal-pathspecs','diff','--no-ext-diff','--no-color','--binary','--unified=3','HEAD','--',e['path']],root).stdout
 binary=b'GIT binary patch' in data
 return {'text':'[Binary file diff omitted.]' if binary else _redact_diff(_text(data[:2000000])),'binary':binary,'truncated':len(data)>2000000}
def scan_text(content,path='(input)'):
 found=[]
 for n,line in enumerate(content.splitlines(),1):
  for kind,pattern in RULES:
   m=re.search(pattern,line)
   if m:
    value=m.group(1) if kind=='credential assignment' and m.lastindex else m.group(0)
    if len(value)>=6 and not any(x in value.lower() for x in SAFE):found.append({'file':path,'line':n,'type':kind})
    break
 return found

def _outgoing_commits(root,remote_head):
 args=['git','rev-list','--reverse',f'{remote_head}..HEAD'] if remote_head else ['git','rev-list','--reverse','HEAD']
 return _text(_run(args,root).stdout).splitlines()
def _scan_outgoing(root,remote_head):
 """Scan changed file contents at every outgoing commit, including commits made outside this UI."""
 findings=[]
 for commit in _outgoing_commits(root,remote_head):
  message=_text(_run(['git','show','-s','--format=%B',commit],root).stdout)
  findings.extend(scan_text(message,f'(commit {commit[:12]} message)'))
  paths=_text(_run(['git','diff-tree','--root','--no-commit-id','-r','--name-only','-z',commit],root).stdout).split('\0')
  for path in filter(None,paths):
   blob=_run(['git','show',f'{commit}:{path}'],root,check=False)
   if blob.returncode:continue
   findings.extend(scan_text(_text(blob.stdout),path))
 return findings
def _scan_paths(root,paths):
 found=[]
 for p in paths:
  data,ok=_file(root,p)
  if ok and data is not None and b'\0' not in data:found.extend(scan_text(_text(data),p))
 return found
def _scan_staged(root):
 diff=_text(_run(['git','diff','--cached','--no-ext-diff','--no-color','--unified=0'],root).stdout);found=[];path='(staged)';n=0
 for line in diff.splitlines():
  if line.startswith('+++ b/'):path=line[6:]
  elif line.startswith('@@'):
   m=re.search(r'\+(\d+)',line)
   if m:n=int(m.group(1))-1
  elif line.startswith('+') and not line.startswith('+++'):
   n+=1
   for x in scan_text(line[1:],path):x['line']=n;found.append(x)
 return found
def _gh():
 cli=shutil.which('gh')
 if not cli:return {'available':False,'authenticated':False,'message':'GitHub CLI is missing. Install it and run gh auth login in Termux.'}
 try:r=subprocess.run([cli,'auth','status'],capture_output=True,timeout=10,check=False)
 except (OSError,subprocess.TimeoutExpired):return {'available':True,'authenticated':False,'message':'Could not check GitHub CLI authentication.'}
 return {'available':True,'authenticated':r.returncode==0,'message':'GitHub CLI is authenticated.' if r.returncode==0 else 'Not authenticated. Run gh auth login in Termux; credentials stay backend-side.'}
def repositories():
 cli=shutil.which('gh')
 if not cli:return {'available':False,'repositories':[],'message':'GitHub CLI is missing. Install it and run gh auth login in Termux.'}
 auth=_gh()
 if not auth['authenticated']:return {'available':False,'repositories':[],'message':auth['message']}
 try:r=subprocess.run([cli,'repo','list','--limit','100','--json','nameWithOwner,isPrivate,url'],stdin=subprocess.DEVNULL,capture_output=True,timeout=20,check=False,env=_env())
 except (OSError,subprocess.TimeoutExpired):return {'available':False,'repositories':[],'message':'GitHub repository listing could not complete.'}
 if r.returncode:return {'available':False,'repositories':[],'message':'GitHub repository listing failed. Check CLI network access and account permissions.'}
 try:items=json.loads(r.stdout)
 except (TypeError,json.JSONDecodeError):return {'available':False,'repositories':[],'message':'GitHub returned an invalid repository list.'}
 if not isinstance(items,list) or len(items)>100:return {'available':False,'repositories':[],'message':'GitHub returned an invalid repository list.'}
 result=[]
 for item in items:
  if not isinstance(item,dict) or not isinstance(item.get('nameWithOwner'),str) or not isinstance(item.get('isPrivate'),bool) or not isinstance(item.get('url'),str) or not item['url'].startswith('https://'):
   return {'available':False,'repositories':[],'message':'GitHub returned an invalid repository entry.'}
  result.append({'name':item['nameWithOwner'][:200],'private':item['isPrivate'],'url':item['url'][:500]})
 return {'available':True,'repositories':result,'message':f'Loaded {len(result)} repositories from GitHub CLI.'}
def status():
 try:
  root=_repo();ident=_ident(root);entries=_entries(root)
  return {'available':True,**ident,'files':[{**e,'diff':_diff(root,e)} for e in entries],'staged_count':sum(e['staged'] for e in entries),'changed_count':len(entries),'auth':_gh(),'warning':'V3 publishing is intended for v3-dev; branch is unchanged.' if ident['branch']!='v3-dev' else None}
 except GitError as e:return {'available':False,'error':str(e),'files':[],'auth':_gh()}
def _branch(root):
 ident=_ident(root)
 if ident['branch']!='v3-dev':raise GitError('Publishing is restricted to v3-dev. The app will not modify or publish main.')
 return ident
def _finding_message(found):
 where=', '.join(f"{x['file']}:{x['line']} ({x['type']})" for x in found[:20]);return 'Likely secrets detected; publishing blocked. Review locations without sharing values: '+where+'. False positives and missed secrets are possible.'
def stage(paths):
 root=_repo();_branch(root);entries={e['path']:e for e in _entries(root)}
 if not paths or len(paths)!=len(set(paths)):raise GitError('Select unique files to stage.')
 if any((root/p).is_symlink() for p in paths):raise GitError('Symlinks cannot be staged from this interface.')
 for p in paths:
  if p not in entries:raise GitError('A selected file is no longer changed; refresh.')
  if entries[p]['staged']:raise GitError(f'{p} already has staged user changes; unstage it yourself first.')
 found=_scan_paths(root,paths)
 if found:raise GitError(_finding_message(found))
 _run(['git','--literal-pathspecs','add','--',*paths],root);STAGED_BY_UI.setdefault(str(root),set()).update(paths);found=_scan_staged(root)
 if found:
  _run(['git','--literal-pathspecs','reset','-q','HEAD','--',*paths],root,check=False);STAGED_BY_UI.get(str(root),set()).difference_update(paths);raise GitError(_finding_message(found))
 return status()
def unstage(paths):
 root=_repo();_branch(root);entries={e['path']:e for e in _entries(root)};expanded=[]
 if not paths:raise GitError('Select staged files to unstage.')
 for p in paths:
  entry=entries.get(p)
  if not entry or not entry['staged'] or p not in STAGED_BY_UI.get(str(root),set()):raise GitError('Only files staged by this dashboard session can be unstaged here; existing staged user changes are protected.')
  expanded.extend([entry['original_path'],p] if entry.get('original_path') else [p])
 _run(['git','--literal-pathspecs','reset','-q','HEAD','--',*expanded],root);STAGED_BY_UI.get(str(root),set()).difference_update(expanded);return status()
def _env():
 e=os.environ.copy();e['GIT_TERMINAL_PROMPT']='0';return e
def _check(name,args,cwd,timeout=300):
 start=time.monotonic()
 try:
  p=subprocess.run(args,cwd=cwd,env=_env(),capture_output=True,timeout=timeout,check=False)
  return {'name':name,'passed':p.returncode==0,'exit_code':p.returncode,'duration_seconds':round(time.monotonic()-start,2),'output':_redact_diff(_text(p.stdout)[-3000:]),'error':_redact_diff(_text(p.stderr)[-3000:])}
 except (OSError,subprocess.TimeoutExpired) as e:return {'name':name,'passed':False,'exit_code':None,'duration_seconds':round(time.monotonic()-start,2),'output':'','error':f'{type(e).__name__}: validation could not complete.'}
def validate(root):
 top=Path(_text(_run(['git','rev-parse','--show-toplevel'],root).stdout).strip())
 checks=[_check('Backend tests',['python','-m','unittest','discover','-s','backend','-p','test*.py'],top),_check('Python syntax',['python','-m','compileall','-q','backend/app'],top),_check('Frontend tests',['npm','test'],top/'frontend'),_check('Frontend production build (TypeScript + Vite)',['npm','run','build'],top/'frontend')]
 return {'checks':checks,'passed':all(x['passed'] for x in checks)}
def _selected_diff(root,paths):
 fd,index=tempfile.mkstemp(prefix='uad-git-index-');os.close(fd);os.unlink(index);env=_env();env['GIT_INDEX_FILE']=index
 try:
  _run(['git','read-tree','HEAD'],root,env=env);_run(['git','--literal-pathspecs','add','-A','--',*paths],root,env=env)
  return _run(['git','diff','--cached','--no-ext-diff','--no-color','--binary','--stat','--patch'],root,env=env).stdout
 finally:
  try:os.unlink(index)
  except OSError:pass
def _hash(ident,paths,msg,diff):
 obj={'head':ident['head'],'branch':ident['branch'],'paths':paths,'message':msg,'diff':hashlib.sha256(diff).hexdigest()};return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def _approval(kind,digest,**info):
 token=uuid.uuid4().hex
 if len(APPROVALS)>200:APPROVALS.clear()
 APPROVALS[token]={'kind':kind,'digest':digest,'time':time.monotonic(),**info};return token
def _consume(token,kind,digest):
 item=APPROVALS.pop(token or '',None)
 if not item or item['kind']!=kind or item['digest']!=digest or time.monotonic()-item['time']>TTL:raise GitError(f'Current unused {kind} approval required; approvals expire after 10 minutes.')
 return item
def _approved_repo(item):
 root=_repo()
 if str(root)!=item.get('repo'):raise GitError('Active repository changed after approval; create a new review.')
 return root
def commit_preview(paths,message):
 root=_repo();ident=_branch(root);message=message.strip();entries={e['path']:e for e in _entries(root)}
 if not message or len(message)>200:raise GitError('Commit message must be 1-200 characters.')
 if scan_text(message,'(commit message)'):raise GitError('Likely secret detected in the commit message; publishing blocked.')
 if not paths or len(paths)!=len(set(paths)) or any(p not in entries for p in paths):raise GitError('Select changed files; refresh if the status changed.')
 if any(not entries[p]['staged'] or p not in STAGED_BY_UI.get(str(root),set()) or entries[p]['unstaged'] for p in paths):raise GitError('Select only files staged in this dashboard session with no later unstaged edits. Refresh/re-stage to review again.')
 selected=[]
 for p in paths:
  e=entries[p];selected.extend([e['original_path'],p] if e.get('original_path') else [p])
 diff=_selected_diff(root,selected)
 if not diff.strip():raise GitError('Selected files have no changes.')
 found=_scan_paths(root,paths)+_scan_staged(root)
 if found:raise GitError(_finding_message(found))
 checks=validate(root);token=_approval('commit',_hash(ident,selected,message,diff),repo=str(root),paths=selected,message=message) if checks['passed'] else None
 lines=_text(diff).splitlines();added=sum(x.startswith('+') and not x.startswith('+++') for x in lines);removed=sum(x.startswith('-') and not x.startswith('---') for x in lines)
 return {'repository':ident['name'],'branch':ident['branch'],'remote':ident['remote'],'files':paths,'file_count':len(paths),'added_lines':added,'removed_lines':removed,'diff':_redact_diff(_text(diff)),'commit_message':message,'secret_scan':{'passed':True,'findings':[]},'validation':checks,'can_approve':checks['passed'],'approval':token,'expires_in_seconds':TTL if token else None}
def commit(approval,reviewed):
 if not reviewed:raise GitError('Explicit commit review confirmation is required.')
 item=APPROVALS.get(approval or '')
 if not item or item['kind']!='commit':raise GitError('Current unused commit approval required.')
 root=_approved_repo(item);ident=_branch(root);paths=item['paths'];msg=item['message'];diff=_selected_diff(root,paths)
 _consume(approval,'commit',_hash(ident,paths,msg,diff))
 found=_scan_paths(root,paths)+_scan_staged(root)
 if found:raise GitError(_finding_message(found))
 entries={e['path']:e for e in _entries(root)}
 if any(p not in STAGED_BY_UI.get(str(root),set()) or (p in entries and entries[p]['unstaged']) for p in paths):raise GitError('Staged selection changed after preview; create a new stage review.')
 if not validate(root)['passed']:raise GitError('Required validation failed; create a new preview.')
 fd,index=tempfile.mkstemp(prefix='uad-commit-index-');os.close(fd);os.unlink(index);env=_env();env['GIT_INDEX_FILE']=index
 try:
  _run(['git','read-tree','HEAD'],root,env=env);_run(['git','--literal-pathspecs','add','-A','--',*paths],root,env=env);_run(['git','-c','core.hooksPath=/dev/null','-c','commit.gpgsign=false','commit','-m',msg],root,timeout=60,env=env)
  _run(['git','--literal-pathspecs','reset','-q','HEAD','--',*paths],root)
 finally:
  try:os.unlink(index)
  except OSError:pass
 STAGED_BY_UI.get(str(root),set()).difference_update(paths)
 return {'commit':_text(_run(['git','rev-parse','HEAD'],root).stdout).strip(),'repository':ident['name'],'branch':ident['branch'],'files':paths,'message':_redact_diff(msg),'pushed':False}
def _remote(root,ident):
 if not ident['remote']:raise GitError('No origin remote is configured.')
 _run(['git','fetch','--no-tags','--no-write-fetch-head','origin',f"refs/heads/{ident['branch']}"],root,timeout=60)
 r=_run(['git','ls-remote','origin',f"refs/heads/{ident['branch']}"],root,timeout=30,check=False);head=_text(r.stdout).split()[0] if r.stdout.split() else None
 if not head:
  count=_run(['git','rev-list','--count','HEAD'],root)
  return {'remote_head':None,'outgoing':int(count.stdout or b'0'),'incoming':0,'diverged':False}
 a=_run(['git','rev-list','--count',f'{head}..HEAD'],root,check=False);b=_run(['git','rev-list','--count',f'HEAD..{head}'],root,check=False)
 if a.returncode or b.returncode:raise GitError('Could not compare remote history safely.')
 ahead=int(a.stdout or b'0');behind=int(b.stdout or b'0');return {'remote_head':head,'outgoing':ahead,'incoming':behind,'diverged':behind>0}
def _push_digest(root,ident,state,commits):
 obj={'repo':str(root),'branch':ident['branch'],'head':ident['head'],'remote_id':ident['remote_id'],'remote_head':state['remote_head'],'commits':commits}
 return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def push_preview():
 root=_repo();ident=_branch(root);auth=_gh()
 if not auth['authenticated']:raise GitError(auth['message'])
 state=_remote(root,ident)
 if state['diverged']:raise GitError('Remote branch has commits missing locally; push blocked.')
 if state['outgoing']<1:raise GitError('There are no outgoing commits to push.')
 commits=_outgoing_commits(root,state['remote_head'])
 if not commits:raise GitError('Could not identify outgoing commits safely.')
 found=_scan_outgoing(root,state['remote_head'])
 if found:raise GitError(_finding_message(found))
 digest=_push_digest(root,ident,state,commits)
 token=_approval('push',digest,repo=str(root),identity=ident,state=state,commits=commits)
 return {'repository':ident['name'],'remote':ident['remote'],'branch':ident['branch'],'target_branch':'v3-dev','outgoing_commits':len(commits),'incoming_commits':state['incoming'],'remote_head':state['remote_head'],'approval':token,'expires_in_seconds':TTL}
def push(approval,reviewed):
 if not reviewed:raise GitError('Explicit push confirmation is required immediately before pushing.')
 item=APPROVALS.get(approval or '')
 if not item or item['kind']!='push':raise GitError('Current unused push approval required.')
 root=_approved_repo(item);ident=_branch(root)
 if ident['head']!=item['identity']['head']:raise GitError('Commit changed after push approval.')
 if ident['remote_id']!=item['identity']['remote_id']:raise GitError('Repository remote changed after push approval.')
 state=_remote(root,ident)
 if state['diverged'] or state['remote_head']!=item['state']['remote_head']:raise GitError('Remote changed or diverged after review; push blocked.')
 commits=_outgoing_commits(root,state['remote_head'])
 if commits!=item['commits']:raise GitError('Outgoing commits changed after push approval.')
 digest=_push_digest(root,ident,state,commits)
 _consume(approval,'push',digest)
 found=_scan_outgoing(root,state['remote_head'])
 if found:raise GitError(_finding_message(found))
 # Explicit refspec, no force option; target is backend-enforced v3-dev.
 _run(['git','push','--','origin','HEAD:refs/heads/v3-dev'],root,timeout=120)
 return {'pushed':True,'repository':ident['name'],'remote':ident['remote'],'branch':ident['branch'],'target_branch':'v3-dev','commit':ident['head'],'deployment':'Not triggered.'}

def history():
 try:
  root=_repo();data=_text(_run(['git','log','-8','--format=%H%x09%h%x09%ad%x09%s','--date=iso-strict'],root).stdout)
  return [dict(zip(('hash','short_hash','date','message'),(*x.split('\t',3)[:3],_redact_diff(x.split('\t',3)[3])))) for x in data.splitlines() if len(x.split('\t',3))==4]
 except GitError:return []
