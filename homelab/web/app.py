"""Web dashboard: FastAPI + Jinja2 + HTMX. Read-mostly; the worker does all TCG and YouTube work."""
import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from homelab import redact
from homelab.clock import SystemClock
from homelab.config import Settings, load_settings
from homelab.db import connect as db_connect
from homelab.web.routes import budget, home, queue, runs, videos

HERE = Path(__file__).resolve().parent


def create_app(settings: Optional[Settings] = None, connect=None, clock=None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title='Pokemon TCG homelab', docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    redact.register_from_env(os.environ)
    app.state.connect = connect or (lambda: db_connect(settings.database_url))
    app.state.clock = clock or SystemClock()
    app.state.templates = Jinja2Templates(directory=str(HERE / 'templates'))
    app.mount('/static', StaticFiles(directory=str(HERE / 'static')), name='static')
    app.include_router(home.router)
    app.include_router(queue.router)
    app.include_router(runs.router)
    app.include_router(videos.router)
    app.include_router(budget.router)
    return app
