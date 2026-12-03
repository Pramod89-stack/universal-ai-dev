import shutil
from .execution import codex_path
from .database import status as database_status
from .config import IS_PRODUCTION

def get_status():
 if IS_PRODUCTION:
  db = database_status()
  try:
   from .storage import get_storage
   storage=get_storage().health()
  except Exception:
   storage={"available":False,"adapter":"unconfigured","persistent":False}
  from . import jobs
  return {"database": {"available": bool(db.get("available"))}, "storage": storage,
          "queue": jobs.health(),
          "worker": {"available":False,"execution_enabled":False,"isolation_verified":False},
          "integrations": {}, "platform": "hosted"}
 tools = {'python': ['python', 'python3'], 'git': ['git'], 'github_cli': ['gh'], 'codex_cli': ['codex'], 'node': ['node'], 'vercel_cli': ['vercel']}
 found = {}
 for name, candidates in tools.items():
  executable = next((shutil.which(cmd) for cmd in candidates if shutil.which(cmd)), None)
  found[name] = {'available': executable is not None, 'path': executable}
 found['codex_cli'] = {'available': codex_path() is not None, 'path': codex_path()}
 from . import jobs
 return {'tools': found, 'database': database_status(), 'queue': jobs.health(),
  'worker': {'available':False,'execution_enabled':False,'isolation_verified':False}, 'integrations': {
  'openai_compatible': {'configured': bool(__import__('os').environ.get('OPENAI_API_KEY')), 'available': False},
  'chatgpt_planning': {'configured': False, 'available': False, 'note': 'No ChatGPT connection is configured.'},
  'codex_execution': {'configured': bool(found['codex_cli']['available']), 'available': bool(found['codex_cli']['available']), 'note': 'Runs non-interactively with the Codex workspace-write sandbox; Termux cannot fully restrict reads outside the project.'},
 }, 'platform': __import__('platform').system()}
