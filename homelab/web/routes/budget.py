from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from homelab import history_import
from homelab.attention import DAILY_LIMIT
from homelab.budget import BudgetGate
from homelab.web.deps import get_conn
from homelab.youtube_service import YOUTUBE_DAILY_UNITS, youtube_units_today

router = APIRouter()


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
    })



@router.get('/history')
def history(request: Request, conn=Depends(get_conn)):
    return request.app.state.templates.TemplateResponse(request, 'history.html', {
        'names': history_import.live_run_blockers(conn),
        'sets': conn.execute("select id,name from expansions order by name,id").fetchall()})


@router.post('/history/resolve')
def resolve_history(name: str = Form(...), expansion_id: int = Form(...), conn=Depends(get_conn)):
    try:
        history_import.resolve_unmapped(conn, name, expansion_id)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=409)
    return RedirectResponse('/history', status_code=303)
