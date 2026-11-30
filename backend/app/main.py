from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from .database import initialize
from .api import projects, system, tasks

app = FastAPI(title='Universal AI Dev API', version='1.0.0')
app.add_middleware(CORSMiddleware, allow_origins=['http://localhost:5173', 'http://127.0.0.1:5173'], allow_credentials=False, allow_methods=['GET','POST','DELETE'], allow_headers=['Content-Type'])
app.include_router(projects.router)
app.include_router(system.router)
app.include_router(tasks.router)
@app.on_event('startup')
def startup(): initialize()
@app.get('/api/health')
def health(): return {'ok': True, 'service': 'universal-ai-dev'}
