"""Compare SQL accuracy without and with the clarification layer.

    uv run python -m evals.run_eval --limit 3

Both runs use the same model, SQL prompt and database. The only difference is that the
second one may ask a question first, which a simulated user answers with the fixed intent.
"""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import chain, zip_longest
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter

from app.config import get_settings
from app.database import Database, DatabaseUnavailable, QueryTimeout
from app.llm import LLMError
from app.main import create_database, create_llm
from app.pipeline import MAX_CLARIFICATION_ROUNDS, Pipeline
from app.schemas import Clarification, Turn
from evals.compare import Rows, same_answer

DATASET = Path(__file__).parent / "dataset.json"
RESULTS = Path(__file__).parent / "results"

GROUPS = ("ambiguous", "clear", "follow_up")
RETRY_WAIT_SECONDS = 20

# The reply when the assistant asks about a question that was already clear.
NOTHING_TO_ADD = "I meant the question exactly as I wrote it."


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    group: Literal["ambiguous", "clear", "follow_up"]
    history: list[Turn] = []
    question: str
    intent: str | None
    ordered: bool
    reference_sql: str


@dataclass(frozen=True)
class Attempt:
    correct: bool
    sql: str
    rows: Rows
    problem: str | None = None


@dataclass(frozen=True)
class CaseResult:
    case: Case
    repeat: int
    reference: Rows
    without: Attempt
    with_: Attempt
    dialogue: list[Clarification]
    # How long the analysis and the SQL took in the second run, without the final wording.
    seconds: float = 0

    @property
    def asked(self) -> bool:
        return bool(self.dialogue)


def load_cases(limit: int | None = None) -> list[Case]:
    cases = TypeAdapter(list[Case]).validate_json(DATASET.read_bytes())
    # Alternate the groups, so that a small --limit still covers both.
    groups = [[c for c in cases if c.group == g] for g in GROUPS]
    mixed = [case for case in chain.from_iterable(zip_longest(*groups)) if case]
    return mixed[:limit]


def write_and_score(
    pipeline: Pipeline,
    case: Case,
    reference: Rows,
    clarifications: Sequence[Clarification],
    *,
    must_assume: bool = False,
) -> Attempt:
    try:
        run = pipeline.run(
            case.question, clarifications, must_assume=must_assume, history=case.history
        )
    except QueryTimeout:
        return Attempt(correct=False, sql="", rows=[], problem="The query timed out.")
    if run.result is None:
        problem = run.problem.model_dump_json() if run.problem else "No result."
        return Attempt(correct=False, sql=run.sql, rows=[], problem=problem)
    correct = same_answer(reference, run.result.rows, ordered=case.ordered)
    return Attempt(correct=correct, sql=run.sql, rows=run.result.rows)


def run_without(pipeline: Pipeline, case: Case, reference: Rows) -> Attempt:
    return write_and_score(pipeline, case, reference, [])


def run_with(
    pipeline: Pipeline, case: Case, reference: Rows
) -> tuple[Attempt, list[Clarification]]:
    dialogue: list[Clarification] = []
    while True:
        analysis = pipeline.analyse(case.question, dialogue, history=case.history)
        if analysis.status == "unanswerable":
            problem = f"Called unanswerable: {analysis.reasoning}"
            return Attempt(correct=False, sql="", rows=[], problem=problem), dialogue
        ambiguous = analysis.status == "ambiguous"
        if not ambiguous or len(dialogue) == MAX_CLARIFICATION_ROUNDS:
            break
        dialogue.append(
            Clarification(
                question=analysis.clarifying_question or "", answer=case.intent or NOTHING_TO_ADD
            )
        )
    attempt = write_and_score(pipeline, case, reference, dialogue, must_assume=ambiguous)
    return attempt, dialogue


def run_case(
    pipeline: Pipeline, database: Database, case: Case, repeat: int, retries: int
) -> CaseResult:
    """Outages say nothing about accuracy, so the whole case is tried again, never scored."""
    reference = database.run_query(case.reference_sql).rows
    while True:
        try:
            without = run_without(pipeline, case, reference)
            started = time.monotonic()
            with_, dialogue = run_with(pipeline, case, reference)
            seconds = round(time.monotonic() - started, 1)
            return CaseResult(case, repeat, reference, without, with_, dialogue, seconds)
        except LLMError:
            if retries == 0:
                raise
            retries -= 1
            print(f"{case.id}: Gemini is not available. Trying again shortly.", flush=True)
            time.sleep(RETRY_WAIT_SECONDS)


def evaluate(
    pipeline: Pipeline,
    database: Database,
    cases: Sequence[Case],
    repeats: int = 1,
    retries: int = 0,
) -> list[CaseResult]:
    results = []
    for repeat in range(1, repeats + 1):
        for case in cases:
            result = run_case(pipeline, database, case, repeat, retries)
            results.append(result)
            marks = ["ok" if a.correct else "WRONG" for a in (result.without, result.with_)]
            asked = f"asked {len(result.dialogue)}x" if result.asked else "did not ask"
            print(
                f"[{len(results)}/{len(cases) * repeats}] {case.id}: "
                f"without {marks[0]}, with {marks[1]}, {asked}, {result.seconds:.0f} s",
                flush=True,
            )
    return results


def summarise(results: Sequence[CaseResult]) -> dict[str, dict[str, int]]:
    summary = {}
    for group in (*GROUPS, "all"):
        chosen = [r for r in results if group in (r.case.group, "all")]
        summary[group] = {
            "answers": len(chosen),
            "correct_without": sum(r.without.correct for r in chosen),
            "correct_with": sum(r.with_.correct for r in chosen),
            "asked": sum(r.asked for r in chosen),
            "fixed": sum(r.with_.correct and not r.without.correct for r in chosen),
            "broken": sum(r.without.correct and not r.with_.correct for r in chosen),
        }
    return summary


def format_summary(summary: dict[str, dict[str, int]]) -> str:
    def share(count: int, total: int) -> str:
        return f"{count}/{total} ({count / total:.0%})" if total else "none"

    header = ("Questions", "Without", "With", "Asked", "Fixed", "Broken")
    table = [header]
    for group, s in summary.items():
        total = s["answers"]
        table.append(
            (
                group,
                share(s["correct_without"], total),
                share(s["correct_with"], total),
                share(s["asked"], total),
                str(s["fixed"]),
                str(s["broken"]),
            )
        )
    lines = ["".join(cell.ljust(15) for cell in row).rstrip() for row in table]
    lines.insert(1, "-" * 81)
    lines += [
        "",
        "Without and With: correct answers without and with the clarification layer.",
        "Asked: for clear and follow-up questions, lower is better. None needed asking.",
        "Fixed and Broken: answers that clarification turned right, and turned wrong.",
        "Bias: clarification receives the user's intent, so it should win on ambiguous questions.",
    ]
    return "\n".join(lines)


def save(results: Sequence[CaseResult], summary: dict, model: str, thinking_level: str) -> Path:
    def attempt(a: Attempt) -> dict:
        return asdict(a)

    report = {
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": model,
        "thinking_level": thinking_level,
        "median_seconds": median(r.seconds for r in results),
        "summary": summary,
        "cases": [
            {
                **r.case.model_dump(),
                "repeat": r.repeat,
                "reference_rows": r.reference,
                "without_clarification": attempt(r.without),
                "with_clarification": attempt(r.with_),
                "asked": r.asked,
                "seconds": r.seconds,
                "dialogue": [c.model_dump() for c in r.dialogue],
            }
            for r in results
        ],
    }
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate the clarification layer.")
    parser.add_argument("--limit", type=positive, help="run only the first N cases")
    parser.add_argument("--repeats", type=positive, default=1, help="run every case N times")
    parser.add_argument(
        "--retries",
        type=int,
        default=0,
        help="when Gemini is not available, wait and try a case again up to N times",
    )
    options = parser.parse_args(arguments)

    cases = load_cases(options.limit)
    # Per case: one SQL draft without; one analysis and one SQL draft with; and one more
    # analysis for each question asked.
    calls = options.repeats * sum(4 if case.group == "ambiguous" else 3 for case in cases)
    print(f"{len(cases)} cases x {options.repeats}, about {calls} Gemini calls or more.\n")

    settings = get_settings()
    database = create_database(settings)
    # No backup model, so that the score belongs to one model.
    llm = create_llm(settings.model_copy(update={"gemini_backup_model": ""}))
    pipeline = Pipeline(llm, database, settings.allowed_tables)
    try:
        with database:
            results = evaluate(pipeline, database, cases, options.repeats, options.retries)
    except (LLMError, DatabaseUnavailable) as error:
        cause = "Gemini" if isinstance(error, LLMError) else "The database"
        print(f"\nStopped: {cause} is not available ({error}). Nothing was scored or saved.")
        return 1

    summary = summarise(results)
    path = save(results, summary, settings.gemini_model, settings.gemini_thinking_level)
    seconds = median(r.seconds for r in results)
    print(f"\n{format_summary(summary)}\n\nMedian time: {seconds:.1f} s for analysis and SQL.")
    print(f"\nEvery question, SQL query and result: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
