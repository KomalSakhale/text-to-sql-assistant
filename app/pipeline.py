"""The flow from question to answer."""

import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date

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


class Pipeline:
    def __init__(
        self,
        llm: LLM,
        database: Database,
        allowed_tables: Collection[str],
        today: Callable[[], date] = date.today,
    ) -> None:
        self._llm = llm
        self._database = database
        self._demo = Source("public", allowed_tables, prompts.BUSINESS_RULES)
        self._today = today

    def ask(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        history: Sequence[Turn] = (),
    ) -> AskResponse:
        analysis = self.analyse(question, clarifications, source, history=history)
        if analysis.status == "unanswerable":
            return Unanswerable(message=analysis.reasoning)

        must_assume = analysis.status == "ambiguous"
        if must_assume and len(clarifications) < MAX_CLARIFICATION_ROUNDS:
            return NeedsClarification(
                question=analysis.clarifying_question or "", options=analysis.options
            )

        run = self.run(question, clarifications, source, must_assume=must_assume, history=history)
        if run.problem or run.result is None:
            return run.problem or Failed(message="No working query could be built.")

        system, prompt = prompts.answer_prompt(
            question, clarifications, run.sql, run.result, history
        )
        answer = self._llm.generate(system, prompt, AnswerText).answer
        return Answered(
            answer=answer,
            sql=run.sql,
            assumptions=run.assumptions,
            columns=run.result.columns,
            rows=run.result.rows,
            truncated=run.result.truncated,
        )

    def analyse(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        history: Sequence[Turn] = (),
    ) -> Analysis:
        source = source or self._demo
        schema = self._database.describe_schema(source.tables, source.schema)
        system, prompt = prompts.analysis_prompt(
            schema, question, clarifications, self._today(), rules=source.rules, history=history
        )
        return self._llm.generate(system, prompt, Analysis)

    def run(
        self,
        question: str,
        clarifications: Sequence[Clarification],
        source: Source | None = None,
        *,
        must_assume: bool = False,
        history: Sequence[Turn] = (),
    ) -> QueryRun:
        """Write the SQL, validate it and run it, with one repair attempt."""
        source = source or self._demo
        schema = self._database.describe_schema(source.tables, source.schema)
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
        draft: SQLDraft | None = None
        assumptions: list[str] = []

        for _ in range(MAX_SQL_ATTEMPTS):
            draft = self._llm.generate(system, prompt, SQLDraft)
            assumptions = draft.assumptions
            if must_assume and not assumptions:
                assumptions = [UNSTATED_ASSUMPTION]
            try:
                sql = validate(draft.sql, source.tables, source.schema)
                result = self._database.run_query(sql, source.schema)
                return QueryRun(sql=sql, assumptions=assumptions, result=result)
            except SQLRejected as error:
                logger.warning("SQL rejected: %s | %s", error, draft.sql)
                problem = Blocked(reason=str(error))
                message = str(error)
            except QueryFailed as error:
                logger.warning("SQL failed: %s | %s", error, draft.sql)
                problem = Failed(message="No working query could be built for this question.")
                message = str(error)
            prompt = prompts.repair_prompt(first_prompt, draft.sql, message)

        return QueryRun(sql=draft.sql if draft else "", assumptions=assumptions, problem=problem)
