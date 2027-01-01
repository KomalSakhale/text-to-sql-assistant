"""All Pydantic models: what the LLM must return, and what the API accepts and returns."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, SecretStr, StringConstraints, model_validator

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
UserText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Option(BaseModel):
    label: NonEmptyText = Field(description="Short button text, one to four words.")
    meaning: NonEmptyText = Field(
        description="One plain sentence saying exactly what this choice means."
    )


# --- LLM outputs. Fields are required but may be null, which Gemini handles best. ---


class Analysis(BaseModel):
    reasoning: str = Field(
        description="One or two short plain English sentences. Shown to the user when the "
        "status is unanswerable, so do not mention SQL, tables or columns."
    )
    status: Literal["clear", "ambiguous", "unanswerable"]
    clarifying_question: str | None = Field(
        description="One short question when the status is ambiguous, otherwise null."
    )
    options: list[Option] = Field(
        description="Two to four options when the status is ambiguous, otherwise empty."
    )

    @model_validator(mode="after")
    def ambiguous_needs_a_question_and_options(self) -> "Analysis":
        if self.status == "ambiguous":
            if not (self.clarifying_question or "").strip():
                raise ValueError("an ambiguous question needs a clarifying question")
            if not 2 <= len(self.options) <= 4:
                raise ValueError("an ambiguous question needs two to four options")
        # Gemini often leaves it empty for a clear question, where nobody reads it.
        if self.status == "unanswerable" and not self.reasoning.strip():
            raise ValueError("the user needs to know why there is no answer")
        return self


class SQLDraft(BaseModel):
    sql: NonEmptyText = Field(description="One PostgreSQL SELECT statement, without markdown.")
    assumptions: list[NonEmptyText] = Field(
        description="Choices made that the user did not state, in plain English. Often empty."
    )


class AnswerText(BaseModel):
    answer: NonEmptyText = Field(description="One to three plain English sentences.")


# --- API ---


class Clarification(BaseModel):
    question: UserText
    answer: UserText


class Turn(BaseModel):
    """An earlier question that was answered, so that a follow-up can refer to it."""

    question: UserText
    clarifications: list[Clarification] = Field(default=[], max_length=10)
    sql: str = Field(max_length=10_000)
    answer: str = Field(max_length=4000)


DEMO_ID = "demo"


class AskRequest(BaseModel):
    dataset: str = Field(default=DEMO_ID, max_length=40, description="An id from GET /datasets.")
    question: UserText
    clarifications: list[Clarification] = Field(default=[], max_length=10)
    history: list[Turn] = Field(
        default=[], max_length=3, description="The last answered questions, oldest first."
    )


class Answered(BaseModel):
    status: Literal["answered"] = "answered"
    answer: str
    sql: str
    assumptions: list[str]
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool = Field(description="True when only the first rows are included.")


class RowsFound(BaseModel):
    """Sent ahead of Answered to a page that asks for it, while the answer is being written."""

    status: Literal["rows"] = "rows"
    sql: str
    assumptions: list[str]
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


class NeedsClarification(BaseModel):
    status: Literal["needs_clarification"] = "needs_clarification"
    question: str
    options: list[Option]


class Unanswerable(BaseModel):
    status: Literal["unanswerable"] = "unanswerable"
    message: str


class Blocked(BaseModel):
    status: Literal["blocked"] = "blocked"
    reason: str


class Failed(BaseModel):
    status: Literal["failed"] = "failed"
    message: str


AskResponse = Annotated[
    Answered | NeedsClarification | Unanswerable | Blocked | Failed,
    Field(discriminator="status"),
]


class DatasetColumn(BaseModel):
    name: str
    type: str


class DatasetTable(BaseModel):
    name: str
    rows: int
    columns: list[DatasetColumn]


class Dataset(BaseModel):
    id: str
    name: str
    source: str = Field(description="Where the data came from, such as a file name.")
    built_in: bool = False
    tables: list[DatasetTable]
    examples: list[str] = Field(description="Questions to try.")
    notes: list[str] = Field(default=[], description="How unclear values were read.")
    rules: str = Field(default="", description="What the user told the assistant about the data.")
    owner: str = ""
    mine: bool = Field(default=False, description="True when this user may change or delete it.")
    shared: bool = Field(default=False, description="True when every account can ask about it.")
    private_columns: dict[str, list[str]] = Field(
        default={}, description="For each table, the columns that the AI cannot see."
    )


class DatasetList(BaseModel):
    datasets: list[Dataset]


class DatasetRules(BaseModel):
    rules: Annotated[str, StringConstraints(strip_whitespace=True, max_length=3000)]


class DatasetSharing(BaseModel):
    shared: bool


class PrivateColumns(BaseModel):
    private_columns: dict[str, list[str]]


class Credentials(BaseModel):
    username: Annotated[
        str,
        StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[A-Za-z0-9_.-]{3,30}$"),
    ]
    password: SecretStr = Field(min_length=10, max_length=200)


NewPassword = Annotated[SecretStr, Field(min_length=10, max_length=200)]


class PasswordReset(Credentials):
    """The password is the new one."""

    recovery_code: SecretStr = Field(min_length=1, max_length=100)


class PasswordChange(BaseModel):
    current_password: SecretStr = Field(max_length=200)
    new_password: NewPassword


class PasswordCheck(BaseModel):
    current_password: SecretStr = Field(max_length=200)


class RecoveryCode(BaseModel):
    recovery_code: str = Field(description="Shown once. Only a hash of it is kept.")


class SessionInfo(BaseModel):
    username: str | None = Field(description="Null when nobody is signed in.")
    guest: bool = False
    can_sign_up: bool
    can_be_guest: bool
    can_share: bool
    max_import_mb: int
    has_recovery_code: bool = False
    recovery_code: str | None = Field(
        default=None, description="Shown once, after creating an account or a new password."
    )


class Preview(BaseModel):
    columns: list[str]
    rows: list[list[Any]]


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class PostgresImport(BaseModel):
    """Connection details, used once to copy the tables and never saved."""

    name: str = Field(default="", max_length=80)
    host: ShortText
    port: int = Field(default=5432, ge=1, le=65535)
    database: ShortText
    user: ShortText
    password: SecretStr = SecretStr("")
    db_schema: ShortText = "public"


class ErrorResponse(BaseModel):
    detail: str


class Health(BaseModel):
    status: Literal["ok"] = "ok"
