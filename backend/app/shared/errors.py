import logging
from uuid import uuid4
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from app.modules.auth.router import AuthError

logger = logging.getLogger(__name__)


class RequestIdMiddleware:
    """Pure ASGI middleware to attach X-Request-ID without BaseHTTPMiddleware hang bugs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        req_id = str(uuid4())
        scope.setdefault("state", {})["request_id"] = req_id

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = req_id
            await send(message)

        await self.app(scope, receive, send_with_request_id)


def install_error_handlers(app):
    from app.modules.ai_assistant.errors import AppError as AiAssistantError
    from app.modules.health.errors import HealthError

    app.add_middleware(RequestIdMiddleware)

    def error(request, status, code, message, details=None, headers=None):
        return JSONResponse(status_code=status, headers=headers, content={"error": {
            "code": code, "message": message, "details": details or [],
            "request_id": getattr(request.state, "request_id", str(uuid4()))}})

    @app.exception_handler(AuthError)
    async def auth(request, exc):
        return error(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(HealthError)
    async def health_error(request, exc):
        return error(request, exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(AiAssistantError)
    async def ai_assistant_error(request, exc):
        return error(request, exc.status_code, exc.code, exc.message, exc.details, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation(request, exc):
        # Never echo input values (passwords/tokens/health information).
        details = [{"field": ".".join(str(x) for x in e["loc"]), "reason": e["type"]} for e in exc.errors()]
        return error(request, 422, "VALIDATION_ERROR", "Dữ liệu không hợp lệ", details)

    @app.exception_handler(HTTPException)
    async def http(request, exc):
        codes = {
            404: "RESOURCE_NOT_FOUND",
            401: "AUTH_REQUIRED",
            403: "FORBIDDEN",
            429: "RATE_LIMITED",
            503: "DEPENDENCY_UNAVAILABLE",
        }
        return error(request, exc.status_code, codes.get(exc.status_code, "HTTP_ERROR"), str(exc.detail), headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        logger.exception("Unhandled exception [request_id=%s]", getattr(request.state, "request_id", "-"))
        return error(request, 500, "INTERNAL_ERROR", "Không thể xử lý yêu cầu")
