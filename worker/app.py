"""Fail-closed worker control-plane scaffold. It does not execute project code."""
import hmac
import os
import threading
from fastapi import FastAPI, Header, HTTPException

TOKEN = os.environ.get('UAD_WORKER_CREDENTIAL') or os.environ.get('UAD_WORKER_TOKEN', '')
API_URL = os.environ.get('UAD_API_URL', '')
WORKER_ID = os.environ.get('UAD_WORKER_ID', '')
stop_event=threading.Event()
thread=None
app = FastAPI(title='Universal AI Dev isolated worker', docs_url=None, redoc_url=None)

@app.on_event('startup')
def start_queue_client():
    global thread
    if API_URL and TOKEN:
        from queue_client import poll
        thread=threading.Thread(target=poll,args=(stop_event,),name='persistent-queue-poller',daemon=True)
        thread.start()

@app.on_event('shutdown')
def stop_queue_client():
    stop_event.set()
    if thread is not None: thread.join(timeout=10)

@app.get('/health')
def health():
    return {'available': bool(TOKEN and API_URL and thread and thread.is_alive()), 'queue_connected': bool(thread and thread.is_alive()), 'worker_id': WORKER_ID or None, 'execution_enabled': False, 'isolation_verified': False}

@app.post('/v1/jobs')
def submit(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(401, 'Worker authentication failed.')
    supplied = authorization[7:].strip()
    if not TOKEN or not supplied or not hmac.compare_digest(supplied, TOKEN):
        raise HTTPException(401, 'Worker authentication failed.')
    raise HTTPException(503, 'Job execution is disabled until an external isolation runtime is verified.')
