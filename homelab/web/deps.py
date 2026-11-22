from fastapi import Request


def get_conn(request: Request):
    """One connection per request, closed when the response is sent."""
    conn = request.app.state.connect()
    try:
        yield conn
    finally:
        conn.close()
