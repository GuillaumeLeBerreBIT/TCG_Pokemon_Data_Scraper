from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from homelab import scheduler
from homelab.attention import DAILY_LIMIT
from homelab.budget import BudgetGate
from homelab.web.deps import get_conn
from homelab.youtube_service import YOUTUBE_DAILY_UNITS, youtube_units_today

router = APIRouter()
MAX_SLOTS = 12


@router.get('/budget')
def budget_page(request: Request, conn=Depends(get_conn)):
    app = request.app
    usage = BudgetGate(app.state.connect, app.state.clock).usage()
    calls = conn.execute(
        "select ts, provider, endpoint, status_code, ok, units, run_id from api_calls "
        "order by id desc limit 50").fetchall()
    return app.state.templates.TemplateResponse(request, 'budget.html', {
        'usage': usage,
        'limit': DAILY_LIMIT,
        'youtube_units': youtube_units_today(conn, app.state.clock),
        'youtube_limit': YOUTUBE_DAILY_UNITS,
        'calls': calls,
        'slots_text': ', '.join(s.strftime('%H:%M') for s in scheduler.get_slots(conn)),
    })


@router.post('/settings/slots')
def save_slots(request: Request, slots: str = Form(''), conn=Depends(get_conn)):
    parts = [p.strip() for p in slots.split(',') if p.strip()]
    try:
        values = [datetime.strptime(p, '%H:%M').time() for p in parts]
    except ValueError:
        return HTMLResponse('Use HH:MM, comma separated.', status_code=422)
    if not 1 <= len(values) <= MAX_SLOTS:
        return HTMLResponse(f'Use between 1 and {MAX_SLOTS} slots.', status_code=422)
    if len(set(values)) != len(values):
        return HTMLResponse('Slots must be different.', status_code=422)
    scheduler.set_slots(conn, sorted(values))
    return RedirectResponse('/budget', status_code=303)
