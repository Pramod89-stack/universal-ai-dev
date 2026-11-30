"""Safe execution boundary for future adapters. No shell commands are run here."""
from pathlib import Path
from .projects import validate_project_path, list_projects, ProjectError
from .tasks import record_task

class ExecutionUnavailable(RuntimeError): pass

def record_execution_request(project_id: int, project_path: str, request: str):
 """Validate the registered workspace and record intent; execution remains disabled."""
 safe_path = validate_project_path(project_path)
 project = next((p for p in list_projects() if p['id'] == project_id), None)
 if project is None: raise ProjectError('Execution requests must target a registered project.')
 if safe_path != Path(project['path']): raise ProjectError('Execution path must match the registered project folder.')
 record_task('Execution request', project_id, 'execution_request', request[:4000])
 raise ExecutionUnavailable(f'Execution is not enabled. Request recorded for {safe_path.name}.')
