"""FastAPI routes and error handling."""

import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePath
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response, StreamingResponse

from app import sandbox
from app.accounts import SESSION_DAYS, Accounts, User
from app.config import Settings, get_settings
from app.database import Database, DatabaseUnavailable, QueryTimeout
from app.datasets import DatasetStore
from app.guard import BodyLimit, client_address
from app.importers import ImportProblem
from app.limits import Limiter, TooMany
from app.llm import LLM, GeminiLLM, LLMError, LLMWithBackup
from app.pipeline import Memory, Pipeline, Source
from app.prompts import IMPORTED_RULES
from app.schemas import (
    DEMO_ID,
    Answered,
    AskRequest,
    AskResponse,
    Credentials,
    Dataset,
    DatasetColumn,
    DatasetList,
    DatasetRules,
    DatasetSharing,
    DatasetTable,
    ErrorResponse,
    Health,
    PasswordChange,
    PasswordCheck,
    PasswordReset,
    PostgresImport,
    Preview,
    PrivateColumns,
    RecoveryCode,
    RowsFound,
    SessionInfo,
)
from app.storage import Storage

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


SESSION_COOKIE = "session"
MAX_FILES = 20
IMPORT_ERRORS: dict[int | str, dict] = {
    400: {"model": ErrorResponse, "description": "The data could not be imported"},
    413: {"model": ErrorResponse, "description": "Too large"},
}


NDJSON = "application/x-ndjson"  # one JSON value on each line


def as_lines(
    reply: AskResponse | RowsFound, steps: Iterator[AskResponse | RowsFound]
) -> Iterator[str]:
    yield f"{reply.model_dump_json()}\n"
    try:
        for step in steps:
            yield f"{step.model_dump_json()}\n"
    except LLMError as error:
        # The user already sees the rows, which matter most.
        logger.error("The rows could not be described", exc_info=error)
        found = reply.model_dump(exclude={"status"})
        yield f"{Answered(answer=NOT_DESCRIBED, **found).model_dump_json()}\n"


NOT_DESCRIBED = "Here is what I found. The AI service could not describe it just now."


def create_llm(settings: Settings) -> LLM:
    first = create_gemini(settings, settings.gemini_model)
    if not settings.gemini_backup_model:
        return first
    return LLMWithBackup(first, create_gemini(settings, settings.gemini_backup_model))


def create_gemini(settings: Settings, model: str) -> GeminiLLM:
    return GeminiLLM(
        settings.gemini_api_key,
        model,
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
    storage = Storage(
        settings.import_database_url.get_secret_value(),
        wait_seconds=settings.database_wait_seconds,
    )
    accounts = Accounts(storage, allow_sign_up=settings.allow_sign_up)
    store = DatasetStore(
        storage,
        max_datasets=settings.max_datasets_per_account,
        max_database_mb=settings.max_database_mb,
    )
    wrong_passwords = Limiter(10, 900, "Too many tries. Please wait 15 minutes.")
    # For each address, so that nobody can try one password on many names.
    all_sign_ins = Limiter(60, 900, "Too many tries. Please wait 15 minutes.")
    sign_ups = Limiter(20, 3600, "Too many new accounts. Please try again later.")
    address_questions = Limiter(
        settings.questions_per_hour_per_address,
        3600,
        "Your network has asked a lot of questions in the last hour. Please try again later.",
    )
    questions = Limiter(
        settings.questions_per_hour,
        3600,
        "You have asked a lot of questions in the last hour. Please try again later.",
    )
    all_questions = Limiter(
        settings.all_accounts_questions_per_day,
        24 * 3600,
        "This site has answered a lot of questions today. Please try again tomorrow.",
    )
    max_bytes = settings.largest_import_mb * 1024 * 1024
    too_large = f"Files can be up to {settings.largest_import_mb} MB in total."
    pipeline = Pipeline(
        llm or create_llm(settings),
        database,
        settings.allowed_tables,
        write_ahead=settings.write_sql_ahead,
        memory=Memory(),
    )

    import_limits = {
        "max_rows": settings.import_max_rows,
        "memory_mb": settings.import_memory_mb,
        "max_seconds": settings.import_max_seconds,
    }

    guest_questions = Limiter(
        settings.guest_questions_per_hour,
        3600,
        "You have used the questions of this demo for now. Please try again in an hour.",
    )
    all_guest_questions = Limiter(
        settings.all_guests_questions_per_day,
        24 * 3600,
        "This demo has had a lot of visitors today. Please try again tomorrow.",
    )
    guest_visits = Limiter(30, 3600, "The demo is very busy. Please try again later.")
    all_guest_visits = Limiter(300, 3600, "The demo is very busy. Please try again later.")

    def address(request: Request) -> str:
        return client_address(request, settings.client_address_header)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with database, storage:
            yield

    app = FastAPI(
        title="Text to SQL Query AI Assistant",
        description="Ask a PostgreSQL database questions in plain English. "
        "Sign in on the page or with POST /session first.",
        lifespan=lifespan,
        docs_url="/docs" if settings.api_docs else None,
        redoc_url=None,
    )
    app.add_middleware(BodyLimit, max_upload_bytes=max_bytes + 100_000)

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

    @app.exception_handler(TooMany)
    def handle_too_many(_: Request, error: TooMany) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=429)

    @app.exception_handler(RequestValidationError)
    def handle_invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI would also send back what was typed, which can be a password.
        found = [{"loc": item["loc"], "msg": item["msg"]} for item in error.errors()]
        return JSONResponse({"detail": found}, status_code=422)

    @app.middleware("http")
    async def add_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        page = request.url.path == "/" or request.url.path.startswith("/static/")
        # The browser asks whether its copy of the page is still current, and keeps no data.
        response.headers["Cache-Control"] = "no-cache" if page else "no-store"
        if settings.secure_cookie:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.middleware("http")
    async def guard_changes(request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Other websites must not be able to act through the browser of a signed-in user."""
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
                return JSONResponse({"detail": "Requests from other sites are refused."}, 403)
            length = request.headers.get("content-length", "0")
            if not length.isdigit() or int(length) > max_bytes + 100_000:
                return JSONResponse({"detail": too_large}, 413)
        return await call_next(request)

    def current_user(request: Request) -> User:
        token = request.cookies.get(SESSION_COOKIE)
        user = accounts.find_session(token) if token else None
        if user is None:
            raise HTTPException(401, "Please sign in.")
        return user

    SignedIn = Annotated[User, Depends(current_user)]

    def account_owner(user: SignedIn) -> User:
        if user.guest:
            raise HTTPException(403, "Guests can only use the demo data. Please sign in first.")
        return user

    # For everything that stores something.
    Owner = Annotated[User, Depends(account_owner)]

    def session_info(user: User | None) -> SessionInfo:
        return SessionInfo(
            username=user.username if user else None,
            guest=user.guest if user else False,
            can_sign_up=accounts.can_sign_up(),
            can_be_guest=settings.allow_guests,
            can_share=settings.allow_sharing,
            max_import_mb=settings.largest_import_mb,
            has_recovery_code=user.has_recovery_code if user else False,
        )

    def signed_in(response: Response, user: User, recovery_code: str | None = None) -> SessionInfo:
        response.set_cookie(
            SESSION_COOKIE,
            accounts.start_session(user),
            max_age=SESSION_DAYS * 24 * 3600,
            httponly=True,  # scripts on the page cannot read it
            samesite="strict",
            secure=settings.secure_cookie,
        )
        return session_info(user).model_copy(update={"recovery_code": recovery_code})

    def count_try(request: Request, username: str) -> str:
        """Counted before the check, so that many tries at once cannot slip through."""
        all_sign_ins.count(address(request))
        key = f"{address(request)} {username}"
        wrong_passwords.count(key)
        return key

    def confirm_password(request: Request, user: User, password: str) -> None:
        """For changes that must not be possible for someone who finds an open browser."""
        key = count_try(request, user.username)
        if accounts.check_password(user.username, password) is None:
            raise HTTPException(403, "The current password is wrong.")
        wrong_passwords.forget(key)

    @app.get("/session")
    def session(request: Request) -> SessionInfo:
        token = request.cookies.get(SESSION_COOKIE)
        return session_info(accounts.find_session(token) if token else None)

    @app.post("/session")
    def sign_in(request: Request, response: Response, credentials: Credentials) -> SessionInfo:
        key = count_try(request, credentials.username)
        user = accounts.check_password(
            credentials.username, credentials.password.get_secret_value()
        )
        if user is None:
            raise HTTPException(401, "The user name or password is wrong.")
        wrong_passwords.forget(key)
        return signed_in(response, user)

    @app.delete("/session", status_code=204)
    def sign_out(request: Request, response: Response) -> None:
        if token := request.cookies.get(SESSION_COOKIE):
            accounts.end_session(token)
        response.delete_cookie(SESSION_COOKIE)

    @app.post("/users", status_code=201)
    def sign_up(request: Request, response: Response, credentials: Credentials) -> SessionInfo:
        sign_ups.count(address(request))
        if not accounts.can_sign_up():
            raise HTTPException(403, "New accounts are switched off.")
        created = accounts.create(credentials.username, credentials.password.get_secret_value())
        if created is None:
            raise HTTPException(409, "That user name is taken. Please choose another one.")
        return signed_in(response, *created)

    @app.post("/password-reset")
    def reset_password(request: Request, response: Response, reset: PasswordReset) -> SessionInfo:
        key = count_try(request, reset.username)
        done = accounts.reset_password(
            reset.username,
            reset.recovery_code.get_secret_value(),
            reset.password.get_secret_value(),
        )
        if done is None:
            raise HTTPException(401, "The user name or recovery code is wrong.")
        wrong_passwords.forget(key)
        return signed_in(response, *done)

    @app.put("/account/password", status_code=204)
    def change_password(user: Owner, request: Request, change: PasswordChange) -> None:
        confirm_password(request, user, change.current_password.get_secret_value())
        accounts.change_password(
            user, change.new_password.get_secret_value(), request.cookies[SESSION_COOKIE]
        )

    @app.post("/account/recovery-code")
    def replace_recovery_code(user: Owner, request: Request, check: PasswordCheck) -> RecoveryCode:
        confirm_password(request, user, check.current_password.get_secret_value())
        return RecoveryCode(recovery_code=accounts.replace_recovery_code(user.username) or "")

    @app.post("/guest", status_code=201)
    def start_guest_visit(request: Request, response: Response) -> SessionInfo:
        if not settings.allow_guests:
            raise HTTPException(403, "Please sign in.")
        guest_visits.count(address(request))
        all_guest_visits.count("all")
        return signed_in(response, accounts.create_guest())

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

    def find(user: User, dataset_id: str) -> Dataset:
        # The same reply for data that does not exist and data that belongs to someone else.
        dataset = demo() if dataset_id == DEMO_ID else store.get(user, dataset_id)
        if dataset is None:
            raise HTTPException(404, "That dataset no longer exists.")
        return dataset

    def changed(done: bool) -> None:
        if not done:
            raise HTTPException(404, "That dataset does not exist, or it is not yours to change.")

    # Plain "def" routes: FastAPI runs them in a thread pool, so a slow call blocks no one.
    @app.post(
        "/ask",
        response_model=AskResponse,
        responses={
            200: {
                "description": "The reply. With Accept: application/x-ndjson, an answer comes as "
                'two lines: first its rows, with the status "rows", and then the whole answer.'
            },
            502: {"model": ErrorResponse, "description": "Gemini failed"},
            503: {"model": ErrorResponse, "description": "The database is down"},
            504: {"model": ErrorResponse, "description": "The query timed out"},
        },
    )
    def ask(user: SignedIn, request: AskRequest, visit: Request) -> AskResponse | Response:
        source = None
        if request.dataset != DEMO_ID:
            dataset = find(user, request.dataset)
            rules = IMPORTED_RULES
            if dataset.rules:
                rules += f"\n\nThe owner of the data adds:\n{dataset.rules}"
            source = Source(dataset.id, [table.name for table in dataset.tables], rules)
        address_questions.count(address(visit))
        if user.guest:
            guest_questions.count(user.id)
            all_guest_questions.count("all")
        else:
            questions.count(user.id)
            all_questions.count("all")
        steps = pipeline.steps(
            request.question, request.clarifications, source, history=request.history
        )
        # Errors up to here still get a status code of their own.
        reply = next(steps)
        if NDJSON in visit.headers.get("accept", ""):
            return StreamingResponse(as_lines(reply, steps), media_type=NDJSON)
        for reply in steps:  # noqa: B007 - the last one is the whole answer
            pass
        return reply

    @app.get("/datasets")
    def list_datasets(user: SignedIn) -> DatasetList:
        return DatasetList(datasets=[demo(), *store.list_all(user)])

    @app.post("/datasets/files", status_code=201, responses=IMPORT_ERRORS)
    def import_files(
        user: Owner,
        files: Annotated[list[UploadFile], File()],
        name: Annotated[str, Form(max_length=80)] = "",
    ) -> Dataset:
        if len(files) > MAX_FILES:
            raise ImportProblem(f"Choose up to {MAX_FILES} files at a time.")
        if sum(file.size or 0 for file in files) > max_bytes:
            raise ImportProblem(too_large)
        reserved = store.before_import(user)
        first = PurePath((files[0].filename or "data").replace("\\", "/"))
        source = first.name if len(files) == 1 else f"{len(files)} files"
        with tempfile.TemporaryDirectory() as folder:
            saved = []
            for number, file in enumerate(files):
                path = Path(folder) / str(number)  # never the visitor's own name for it
                with path.open("wb") as copy:
                    shutil.copyfileobj(file.file, copy, 1 << 20)
                file.file.close()  # frees its space on the disk
                saved.append((file.filename or "data", str(path)))
            with sandbox.read("files", saved, reserved=reserved, **import_limits) as tables:
                title = name.strip() or first.stem[:80] or "My data"
                return store.add(user, title, source[:120], tables)

    @app.post("/datasets/postgres", status_code=201, responses=IMPORT_ERRORS)
    def import_postgres(user: Owner, request: PostgresImport) -> Dataset:
        reserved = store.before_import(user)
        source = f"PostgreSQL: {request.database}"
        with sandbox.read(
            "postgres",
            request.host,
            request.port,
            request.database,
            request.user,
            request.password.get_secret_value(),
            request.db_schema,
            max_bytes=max_bytes,
            allow_private=settings.import_from_private_addresses,
            reserved=reserved,
            **import_limits,
        ) as tables:
            return store.add(user, request.name.strip() or request.database[:80], source, tables)

    @app.get("/datasets/{dataset_id}/tables/{table_name}")
    def preview(user: SignedIn, dataset_id: str, table_name: str) -> Preview:
        dataset = find(user, dataset_id)
        table = next((table for table in dataset.tables if table.name == table_name), None)
        if table is None:
            raise HTTPException(404, "That table does not exist.")
        schema = "public" if dataset.built_in else dataset.id
        private = dataset.private_columns.get(table_name, [])
        columns = [column.name for column in table.columns if column.name not in private]
        result = database.first_rows(schema, table_name, columns, 20)
        return Preview(columns=result.columns, rows=result.rows)

    @app.put("/datasets/{dataset_id}/rules", status_code=204)
    def save_rules(user: Owner, dataset_id: str, request: DatasetRules) -> None:
        changed(store.set_rules(user, dataset_id, request.rules))

    @app.put("/datasets/{dataset_id}/sharing", status_code=204)
    def save_sharing(user: Owner, dataset_id: str, request: DatasetSharing) -> None:
        if request.shared and not settings.allow_sharing:
            raise HTTPException(403, "Sharing is switched off on this site.")
        changed(store.set_shared(user, dataset_id, request.shared))

    @app.put(
        "/datasets/{dataset_id}/private-columns",
        status_code=204,
        responses={400: {"model": ErrorResponse}},
    )
    def save_private_columns(user: Owner, dataset_id: str, request: PrivateColumns) -> None:
        changed(store.set_private_columns(user, dataset_id, request.private_columns))

    @app.delete("/datasets/{dataset_id}", status_code=204)
    def delete_dataset(user: Owner, dataset_id: str) -> None:
        changed(store.delete(user, dataset_id))

    @app.get("/health", responses={503: {"model": ErrorResponse}})
    def health() -> Health:
        database.ping()
        return Health()

    # HEAD is what services use that check whether a site is up.
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def chat_screen() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers=PAGE_HEADERS)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


app = create_app()
