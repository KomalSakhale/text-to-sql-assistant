"""FastAPI routes and error handling."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.database import Database, DatabaseUnavailable, QueryTimeout
from app.llm import LLM, GeminiLLM, LLMError
from app.pipeline import Pipeline
from app.schemas import AskRequest, AskResponse, ErrorResponse, Health

logger = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"

# The page loads nothing from other sites and allows no inline script, so text from the LLM
# or the database could not run as code even if it were ever inserted as HTML.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

# Exception -> (status code, the only text a user sees). Details go to the server log.
OUTAGES: dict[type[Exception], tuple[int, str]] = {
    LLMError: (502, "The AI service is not available right now. Please try again shortly."),
    DatabaseUnavailable: (503, "The database is not available right now."),
    QueryTimeout: (504, "That question took too long to work out. Try a narrower question."),
}


def create_llm(settings: Settings) -> GeminiLLM:
    return GeminiLLM(
        settings.gemini_api_key,
        settings.gemini_model,
        thinking_level=settings.gemini_thinking_level,
        timeout_seconds=settings.gemini_timeout_seconds,
        max_attempts=settings.gemini_max_attempts,
    )


def create_database(settings: Settings) -> Database:
    return Database(
        settings.database_url.get_secret_value(),
        wait_seconds=settings.database_wait_seconds,
        statement_timeout_ms=settings.statement_timeout_ms,
        max_rows=settings.max_rows,
    )


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    settings = settings or get_settings()
    database = create_database(settings)
    pipeline = Pipeline(llm or create_llm(settings), database, settings.allowed_tables)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with database:
            yield

    app = FastAPI(
        title="Text to SQL AI Assistant",
        description="Ask a PostgreSQL database questions in plain English. "
        "There is no login, so do not expose this API to a network.",
        lifespan=lifespan,
    )

    def handle_outage(request: Request, error: Exception) -> JSONResponse:
        status, message = next(reply for kind, reply in OUTAGES.items() if isinstance(error, kind))
        logger.error("%s %s -> %s", request.method, request.url.path, status, exc_info=error)
        return JSONResponse({"detail": message}, status_code=status)

    for kind in OUTAGES:
        app.add_exception_handler(kind, handle_outage)

    @app.exception_handler(Exception)
    def handle_unexpected(_: Request, __: Exception) -> JSONResponse:
        # Starlette logs the traceback itself.
        return JSONResponse({"detail": "Something went wrong on the server."}, status_code=500)

    # Plain "def" routes: FastAPI runs them in a thread pool, so a slow call blocks no one.
    @app.post(
        "/ask",
        responses={
            502: {"model": ErrorResponse, "description": "Gemini failed"},
            503: {"model": ErrorResponse, "description": "The database is down"},
            504: {"model": ErrorResponse, "description": "The query timed out"},
        },
    )
    def ask(request: AskRequest) -> AskResponse:
        return pipeline.ask(request.question, request.clarifications)

    @app.get("/health", responses={503: {"model": ErrorResponse}})
    def health() -> Health:
        database.ping()
        return Health()

    @app.get("/", include_in_schema=False)
    def chat_screen() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers=PAGE_HEADERS)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()
