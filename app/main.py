import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.v1.router import api_v1_router
from app.core.config import settings
from app.core.errors import register_exception_handlers
from app.core.logging import RequestIdMiddleware, setup_logging
from app.db.session import check_db_health, engine


class ResponseEnvelopeMiddleware(BaseHTTPMiddleware):
    """
    Gives every failed /api/ request the same error shape:
    {
        "status": false,
        "success": false,
        "status_code": int,
        "message": str,
        "error": { "code": "...", "message": "...", "details": {} },
        "data": null
    }

    Successful responses are left as they are: the body is the payload itself
    (an object or a list), as the OpenAPI schema describes. Errors raised through
    app.core.errors already have this shape; this catches the rest (unknown
    routes, unhandled exceptions, plain HTTPException bodies).
    """

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if not request.url.path.startswith("/api/"):
            res: Response = await call_next(request)
            return res

        try:
            response: Response = await call_next(request)
        except Exception as exc:
            logging.getLogger("inzar.errors").exception(
                "Unhandled exception in request dispatch: %s", exc
            )
            err_str = str(exc)
            if "does not exist" in err_str or "UndefinedTableError" in err_str:
                msg = (
                    "Database table or relation does not exist. "
                    "Please run database migrations (`uv run alembic upgrade head`)."
                )
                code = "database_migration_required"
            else:
                msg = "An unexpected server error occurred"
                code = "internal_server_error"
            return JSONResponse(status_code=500, content=_error_envelope(500, code, msg))

        if response.status_code < 400:
            return response
        if "application/json" not in response.headers.get("content-type", ""):
            return response

        # call_next hands back a streaming response: read the whole body.
        body_bytes = await _read_body(response)
        try:
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else None
        except ValueError:
            body = None

        if isinstance(body, dict) and "status" in body and "error" in body:
            new_content = body_bytes  # already in the error shape
        else:
            error_obj = body.get("error") if isinstance(body, dict) else None
            detail = body.get("detail") if isinstance(body, dict) else None
            msg = (
                (error_obj.get("message") if isinstance(error_obj, dict) else None)
                or (body.get("message") if isinstance(body, dict) else None)
                or (detail if isinstance(detail, str) else None)
                or "Request failed"
            )
            code = (
                error_obj.get("code") if isinstance(error_obj, dict) else None
            ) or _default_error_code(response.status_code)
            new_content = json.dumps(_error_envelope(response.status_code, code, msg)).encode(
                "utf-8"
            )

        headers = {
            k: v
            for k, v in response.headers.items()
            if k.lower() not in ("content-length", "content-type")
        }
        return Response(
            content=new_content,
            status_code=response.status_code,
            headers=headers,
            media_type="application/json",
        )


def _error_envelope(status_code: int, code: str, message: str) -> dict[str, Any]:
    return {
        "status": False,
        "success": False,
        "status_code": status_code,
        "message": message,
        "error": {"code": code, "message": message, "details": {}},
        "data": None,
    }


def _default_error_code(status_code: int) -> str:
    return {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        409: "conflict",
        410: "gone",
        422: "validation_error",
        429: "rate_limited",
    }.get(status_code, "error")


async def _read_body(response: Response) -> bytes:
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return bytes(getattr(response, "body", b""))
    chunks: list[bytes] = []
    async for chunk in iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
    return b"".join(chunks)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if settings.APP_ENV == "production":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    # Startup
    setup_logging(settings.LOG_LEVEL)

    # Auto-run pending database migrations on startup in development
    if settings.APP_ENV == "development":
        try:
            from alembic import command
            from alembic.config import Config

            def _upgrade() -> None:
                alembic_cfg = Config("alembic.ini")
                command.upgrade(alembic_cfg, "head")

            await asyncio.to_thread(_upgrade)
        except Exception as e:
            logging.getLogger("inzar.startup").warning("Auto-migration check notice: %s", e)

    # Default categories and settings: without them nobody can submit a report.
    # Idempotent, so every start (and every API worker) can run it.
    if settings.SEED_ON_STARTUP and settings.APP_ENV != "test":
        try:
            from app.cli import seed_data

            await seed_data()
        except Exception as e:
            logging.getLogger("inzar.startup").warning("Seeding defaults skipped: %s", e)

    # Optional Sentry tracking hook
    if settings.SENTRY_DSN:
        try:
            import sentry_sdk  # type: ignore[import-not-found]

            sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV)
        except Exception:
            pass

    yield
    # Shutdown
    await engine.dispose()


def create_app() -> FastAPI:
    setup_logging(settings.LOG_LEVEL)

    app = FastAPI(
        title="Inzar API",
        description="Crowdsourced real-time local incident reporting platform backend",
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    # Middleware execution stack (Starlette executes in reverse order of addition)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(ResponseEnvelopeMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Error Handlers
    register_exception_handlers(app)

    # Health & Readiness Checks
    @app.get("/healthz", tags=["Health"], summary="Liveness check")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["Health"], summary="Readiness check")
    async def readyz(response: Response) -> dict[str, Any]:
        healthy, message = await check_db_health()
        if not healthy:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {
                "status": "unhealthy",
                "database": "unreachable",
                "error": message,
            }
        return {
            "status": "ready",
            "database": "healthy",
            "postgis": message,
        }

    # Mount API Routers
    app.include_router(api_v1_router)

    return app


app = create_app()
