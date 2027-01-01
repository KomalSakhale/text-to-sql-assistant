"""The flow from question to answer."""

import hashlib
import logging
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from threading import Lock

from pydantic import BaseModel

from app import prompts
from app.database import Database, QueryFailed, QueryResult
from app.llm import LLM
from app.schemas import (
    Analysis,
    Answered,
    AnswerText,
    AskResponse,
    Blocked,
    Clarification,
    Failed,
    NeedsClarification,
    RowsFound,
    SQLDraft,
    Turn,
    Unanswerable,
)
from app.validator import SQLRejected, validate

logger = logging.getLogger(__name__)

MAX_CLARIFICATION_ROUNDS = 2
MAX_SQL_ATTEMPTS = 2  # the first draft and one repair

UNSTATED_ASSUMPTION = (
    "Your question can be read in more than one way. I used the meaning that seemed most likely."
)


@dataclass(frozen=True)
class QueryRun:
    """The outcome of writing and running the SQL. Exactly one of result or problem is set."""

    sql: str  # what ran, or the last draft if nothing did
    assumptions: list[str]
    result: QueryResult | None = None
    problem: Blocked | Failed | None = None


@dataclass(frozen=True)
class Source:
    """The data a question is about: a PostgreSQL schema, its tables and its rules."""

    schema: str
    tables: Collection[str]
    rules: str


class Memory:
    """Replies of the LLM to exactly the same input, so that asking again is instant.

    The input holds the date, the schema, the rules and, for an answer, the rows. So a reply is
    never used again after one of them has changed, and the query itself always runs.
    """

    def __init__(self, size: int = 1000) -> None:
        self._size = size
        self._replies: OrderedDict[str, BaseModel] = OrderedDict()
        self._lock = Lock()

    @staticmethod
    def _key(system: str, prompt: str, output: type[BaseModel]) -> str:
        return hashlib.sha256("\0".join((output.__name__, system, prompt)).encode()).hexdigest()

    def find[Reply: BaseModel](self, system: str, prompt: str, output: type[Reply]) -> Reply | None:
        key = self._key(system, prompt, output)
        with self._lock:
            if key in self._replies:
                self._replies.move_to_end(key)
            return self._replies.get(key)

    def keep(self, system: str, prompt: str, reply: BaseModel) -> None:
        with self._lock:
            self._replies[self._key(system, prompt, type(reply))] = reply
            if len(self._replies) > self._size:
                self._replies.popitem(last=False)


class Pipeline:
    """write_ahead and memory make it faster. The evaluation uses neither, to measure each call."""

    def __init__(
        self,
        llm: LLM,
        database: Database,
        allowed_tables: Collection[str],
        today: Callable[[], date] = date.today,
        *,
        write_ahead: bool = False,
        memory: Memory | None = None,
    ) -> None:
        self._llm = llm
        self._database = database
        self._demo = Source("public", allowed_tables, prompts.BUSINESS_RULES)
        self._today = today
        self._memory = memory or Memory(size=0)
        self._ahead = ThreadPoolExecutor(16, "sql") if write_ahead else None

    def ask(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        history: Sequence[Turn] = (),
    ) -> AskResponse:
        *_, last = self.steps(question, clarifications, source, history=history)
        return last

    def steps(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        history: Sequence[Turn] = (),
    ) -> Iterator[AskResponse | RowsFound]:
        """The reply, and before an answer also its rows, which are ready earlier."""
        source = source or self._demo
        schema = self._database.describe_schema(source.tables, source.schema)
        draft = self._start_draft(question, clarifications, source, schema, history)
        analysis = self.analyse(question, clarifications, source, history=history, schema=schema)
        if analysis.status == "unanswerable":
            yield Unanswerable(message=analysis.reasoning)
            return

        must_assume = analysis.status == "ambiguous"
        if must_assume and len(clarifications) < MAX_CLARIFICATION_ROUNDS:
            yield NeedsClarification(
                question=analysis.clarifying_question or "", options=analysis.options
            )
            return

        run = self.run(
            question,
            clarifications,
            source,
            must_assume=must_assume,
            history=history,
            schema=schema,
            draft=None if must_assume else draft,
        )
        if run.problem or run.result is None:
            yield run.problem or Failed(message="No working query could be built.")
            return

        found = {
            "sql": run.sql,
            "assumptions": run.assumptions,
            "columns": run.result.columns,
            "rows": run.result.rows,
            "truncated": run.result.truncated,
        }
        yield RowsFound(**found)
        system, prompt = prompts.answer_prompt(
            question, clarifications, run.sql, run.result, history
        )
        reply = self._memory.find(system, prompt, AnswerText)
        if reply is None:
            reply = self._llm.generate(system, prompt, AnswerText)
            self._memory.keep(system, prompt, reply)
        yield Answered(answer=reply.answer, **found)

    def _start_draft(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source,
        schema: str,
        history: Sequence[Turn],
    ) -> Future[SQLDraft] | None:
        """Write the SQL in the background, as if the question were clear. Nothing is run yet."""
        if self._ahead is None:
            return None
        system, prompt = prompts.sql_prompt(
            schema, question, clarifications, self._today(), rules=source.rules, history=history
        )
        if self._memory.find(system, prompt, SQLDraft):
            return None
        return self._ahead.submit(self._llm.generate, system, prompt, SQLDraft)

    def analyse(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        history: Sequence[Turn] = (),
        schema: str | None = None,
    ) -> Analysis:
        source = source or self._demo
        schema = schema or self._database.describe_schema(source.tables, source.schema)
        system, prompt = prompts.analysis_prompt(
            schema, question, clarifications, self._today(), rules=source.rules, history=history
        )
        analysis = self._memory.find(system, prompt, Analysis)
        if analysis is None:
            analysis = self._llm.generate(system, prompt, Analysis)
            if analysis.status != "unanswerable":  # asking again should be a real second try
                self._memory.keep(system, prompt, analysis)
        return analysis

    def run(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        must_assume: bool = False,
        history: Sequence[Turn] = (),
        schema: str | None = None,
        draft: Future[SQLDraft] | None = None,
    ) -> QueryRun:
        """Write the SQL, validate it and run it, with one repair attempt.

        draft is the first SQL for the same question, if it is already being written.
        """
        source = source or self._demo
        schema = schema or self._database.describe_schema(source.tables, source.schema)
        system, first_prompt = prompts.sql_prompt(
            schema,
            question,
            clarifications,
            self._today(),
            must_assume=must_assume,
            rules=source.rules,
            history=history,
        )
        prompt = first_prompt
        problem: Blocked | Failed | None = None
        written = self._memory.find(system, first_prompt, SQLDraft)
        if written is None and draft is not None:
            written = draft.result()
        assumptions: list[str] = []

        for attempt in range(MAX_SQL_ATTEMPTS):
            if attempt or written is None:
                written = self._llm.generate(system, prompt, SQLDraft)
            assumptions = written.assumptions
            if must_assume and not assumptions:
                assumptions = [UNSTATED_ASSUMPTION]
            try:
                sql = validate(written.sql, source.tables, source.schema)
                result = self._database.run_query(sql, source.schema)
                self._memory.keep(system, first_prompt, written)  # only SQL that worked
                return QueryRun(sql=sql, assumptions=assumptions, result=result)
            except SQLRejected as error:
                logger.warning("SQL rejected: %s | %s", error, written.sql)
                problem = Blocked(reason=str(error))
                message = str(error)
            except QueryFailed as error:
                logger.warning("SQL failed: %s | %s", error, written.sql)
                problem = Failed(message="No working query could be built for this question.")
                message = str(error)
            prompt = prompts.repair_prompt(first_prompt, written.sql, message)

        return QueryRun(
            sql=written.sql if written else "", assumptions=assumptions, problem=problem
        )
