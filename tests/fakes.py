from pydantic import BaseModel

from app.llm import LLMError
from app.schemas import Analysis, AnswerText, Option, SQLDraft


class FakeLLM:
    """Returns scripted replies in order, and records what it was asked."""

    def __init__(self, *replies: BaseModel | Exception):
        self.replies = list(replies)
        self.calls: list[tuple[type[BaseModel], str, str]] = []

    def generate(self, system, prompt, output):
        self.calls.append((output, system, prompt))
        if not self.replies:
            raise AssertionError(f"Unexpected call for {output.__name__}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        assert isinstance(reply, output), f"Expected {output.__name__}, scripted {reply!r}"
        return reply

    @property
    def outputs(self) -> list[type[BaseModel]]:
        return [output for output, _, _ in self.calls]


def clear() -> Analysis:
    return Analysis(reasoning="Clear.", status="clear", clarifying_question=None, options=[])


def ambiguous() -> Analysis:
    return Analysis(
        reasoning="Best has several meanings.",
        status="ambiguous",
        clarifying_question="How should I measure best?",
        options=[
            Option(label="Units sold", meaning="The most items sold."),
            Option(label="Revenue", meaning="The highest sales value."),
            Option(label="Profit", meaning="The most money made after costs."),
        ],
    )


def unanswerable(reason: str = "The shop does not record the weather.") -> Analysis:
    return Analysis(reasoning=reason, status="unanswerable", clarifying_question=None, options=[])


def draft(sql: str, *assumptions: str) -> SQLDraft:
    return SQLDraft(sql=sql, assumptions=list(assumptions))


def answer(text: str = "Here is the answer.") -> AnswerText:
    return AnswerText(answer=text)


def outage() -> LLMError:
    return LLMError("Gemini request failed: secret detail")


SALES = """
    FROM order_items i JOIN orders o USING (order_id) JOIN products p USING (product_id)
    WHERE o.status = 'completed' GROUP BY p.name ORDER BY 2 DESC LIMIT 1"""
REVENUE = "SUM(i.quantity * i.unit_price * (1 - i.discount))"
TOP_PRODUCT_SQL = {
    "Units sold": f"SELECT p.name, SUM(i.quantity) AS units_sold {SALES}",
    "Revenue": f"SELECT p.name, {REVENUE} AS revenue {SALES}",
    "Profit": f"SELECT p.name, {REVENUE} - SUM(i.quantity * p.unit_cost) AS profit {SALES}",
}
