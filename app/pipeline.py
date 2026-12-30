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
        self._allowed_tables = allowed_tables
        self._today = today

    def ask(self, question: str, clarifications: Sequence[Clarification]) -> AskResponse:
        analysis = self.analyse(question, clarifications)
        if analysis.status == "unanswerable":
            return Unanswerable(message=analysis.reasoning)

        must_assume = analysis.status == "ambiguous"
        if must_assume and len(clarifications) < MAX_CLARIFICATION_ROUNDS:
            return NeedsClarification(
                question=analysis.clarifying_question or "", options=analysis.options
            )

        run = self.run(question, clarifications, must_assume=must_assume)
        if run.problem or run.result is None:
            return run.problem or Failed(message="No working query could be built.")

        system, prompt = prompts.answer_prompt(question, clarifications, run.sql, run.result)
        answer = self._llm.generate(system, prompt, AnswerText).answer
        return Answered(
            answer=answer,
            sql=run.sql,
            assumptions=run.assumptions,
            columns=run.result.columns,
            rows=run.result.rows,
            truncated=run.result.truncated,
        )

    def analyse(self, question: str, clarifications: Sequence[Clarification]) -> Analysis:
        schema = self._database.describe_schema(self._allowed_tables)
        system, prompt = prompts.analysis_prompt(schema, question, clarifications, self._today())
        return self._llm.generate(system, prompt, Analysis)

    def run(
        self, question: str, clarifications: Sequence[Clarification], *, must_assume: bool = False
    ) -> QueryRun:
        """Write the SQL, validate it and run it, with one repair attempt."""
        schema = self._database.describe_schema(self._allowed_tables)
        system, first_prompt = prompts.sql_prompt(
            schema, question, clarifications, self._today(), must_assume=must_assume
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
                sql = validate(draft.sql, self._allowed_tables)
                result = self._database.run_query(sql)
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
