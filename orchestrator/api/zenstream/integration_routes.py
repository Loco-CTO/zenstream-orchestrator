"""Administrator connection diagnostics for external integrations."""

from app.foreground import run_auth, run_control
from app.integration_test_connection import test_integration_connection
from fastapi import APIRouter, HTTPException, Request, Response

from api.zenstream.library_routes import authenticate_admin_request

router = APIRouter()


@router.post("/api/admin/integrations/{provider}/test")
async def test_connection(provider: str, request: Request, response: Response):
    await run_auth(authenticate_admin_request, request)
    try:
        values = await request.json()
        result = await run_control(test_integration_connection, provider, values)
    except (TypeError, ValueError) as error:
        raise HTTPException(400, str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return result
