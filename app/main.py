"""FastAPI routes and error handling."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePath
from typing import Annotated

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.config import Settings, get_settings
from app.database import Database, DatabaseUnavailable, QueryTimeout
from app.datasets import DatasetStore
from app.importers import ImportProblem, RawTable, read_file, read_postgres
from app.llm import LLM, GeminiLLM, LLMError
from app.pipeline import Pipeline, Source
from app.prompts import IMPORTED_RULES
from app.schemas import (
    DEMO_ID,
    AskRequest,
    AskResponse,
    Dataset,
    DatasetColumn,
    DatasetList,
    DatasetRules,
    DatasetTable,
    ErrorResponse,
    Health,
    PostgresImport,
    Preview,
)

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


MAX_FILES = 20
IMPORT_ERRORS: dict[int | str, dict] = {
    400: {"model": ErrorResponse, "description": "The data could not be imported"},
    413: {"model": ErrorResponse, "description": "Too large"},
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


DEMO_EXAMPLES = [
    "Show me the best performing product",
    "What was the total revenue for each month of 2026?",
    "Which customers have never placed an order?",
    "How many orders were refunded in each country?",
]


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    settings = settings or get_settings()
    database = create_database(settings)
    store = DatasetStore(
        settings.import_database_url.get_secret_value(),
        max_rows=settings.import_max_rows,
        wait_seconds=settings.database_wait_seconds,
    )
    max_bytes = settings.import_max_mb * 1024 * 1024
    pipeline = Pipeline(llm or create_llm(settings), database, settings.allowed_tables)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with database, store:
            yield

    app = FastAPI(
        title="Text to SQL Query AI Assistant",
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

    @app.exception_handler(ImportProblem)
    def handle_import_problem(_: Request, error: ImportProblem) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.middleware("http")
    async def guard_changes(request: Request, call_next: RequestResponseEndpoint) -> Response:
        """There is no login, so other websites must not be able to use the user's browser."""
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
                return JSONResponse({"detail": "Requests from other sites are refused."}, 403)
            length = request.headers.get("content-length", "0")
            if not length.isdigit() or int(length) > max_bytes + 100_000:
                return JSONResponse(
                    {"detail": f"Files can be up to {settings.import_max_mb} MB in total."}, 413
                )
        return await call_next(request)

    def demo() -> Dataset:
        tables = database.list_tables(settings.allowed_tables)
        return Dataset(
            id=DEMO_ID,
            name="Demo shop",
            source="Practice data",
            built_in=True,
            tables=[
                DatasetTable(
                    name=name,
                    rows=rows,
                    columns=[DatasetColumn(name=column, type=type_) for column, type_ in columns],
                )
                for name, rows, columns in tables
            ],
            examples=DEMO_EXAMPLES,
        )

    def find(dataset_id: str) -> Dataset:
        dataset = demo() if dataset_id == DEMO_ID else store.get(dataset_id)
        if dataset is None:
            raise HTTPException(404, "That dataset no longer exists.")
        return dataset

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
        source = None
        if request.dataset != DEMO_ID:
            dataset = find(request.dataset)
            rules = IMPORTED_RULES
            if dataset.rules:
                rules += f"\n\nThe owner of the data adds:\n{dataset.rules}"
            source = Source(dataset.id, [table.name for table in dataset.tables], rules)
        return pipeline.ask(request.question, request.clarifications, source)

    @app.get("/datasets")
    def list_datasets() -> DatasetList:
        try:
            return DatasetList(datasets=[demo(), *store.list_all()], can_import=True)
        except (DatabaseUnavailable, ImportProblem):
            # The demo still works if only the import role is missing. If the whole database
            # is down, this raises again and the reply is 503.
            logger.warning("Imported data is not available. See the README about upgrading.")
            return DatasetList(datasets=[demo()], can_import=False)

    @app.post("/datasets/files", status_code=201, responses=IMPORT_ERRORS)
    def import_files(
        files: Annotated[list[UploadFile], File()],
        name: Annotated[str, Form(max_length=80)] = "",
    ) -> Dataset:
        tables: list[RawTable] = []
        size = 0
        for file in files[:MAX_FILES]:
            content = file.file.read(max_bytes + 1)
            size += len(content)
            if size > max_bytes:
                raise ImportProblem(f"Files can be up to {settings.import_max_mb} MB in total.")
            tables += read_file(file.filename or "data", content, settings.import_max_rows)
        if len(files) > MAX_FILES:
            raise ImportProblem(f"Choose up to {MAX_FILES} files at a time.")
        first = PurePath((files[0].filename or "data").replace("\\", "/"))
        source = first.name if len(files) == 1 else f"{len(files)} files"
        return store.add(name.strip() or first.stem[:80] or "My data", source[:120], tables)

    @app.post("/datasets/postgres", status_code=201, responses=IMPORT_ERRORS)
    def import_postgres(request: PostgresImport) -> Dataset:
        tables = read_postgres(
            request.host,
            request.port,
            request.database,
            request.user,
            request.password.get_secret_value(),
            request.db_schema,
            settings.import_max_rows,
        )
        source = f"PostgreSQL: {request.database}"
        return store.add(request.name.strip() or request.database[:80], source, tables)

    @app.get("/datasets/{dataset_id}/tables/{table_name}")
    def preview(dataset_id: str, table_name: str) -> Preview:
        dataset = find(dataset_id)
        if table_name not in {table.name for table in dataset.tables}:
            raise HTTPException(404, "That table does not exist.")
        schema = "public" if dataset.built_in else dataset.id
        result = database.first_rows(schema, table_name, 20)
        return Preview(columns=result.columns, rows=result.rows)

    @app.put("/datasets/{dataset_id}/rules", status_code=204)
    def save_rules(dataset_id: str, request: DatasetRules) -> None:
        if not store.set_rules(dataset_id, request.rules):
            raise HTTPException(404, "That dataset no longer exists.")

    @app.delete("/datasets/{dataset_id}", status_code=204)
    def delete_dataset(dataset_id: str) -> None:
        if not store.delete(dataset_id):
            raise HTTPException(404, "That dataset does not exist or cannot be deleted.")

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
