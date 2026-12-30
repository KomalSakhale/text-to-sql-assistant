"""Runs the real google-genai SDK against a local stand-in for Gemini. No key needed."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr, ValidationError

from app.llm import GeminiLLM, LLMError, LLMWithBackup
from app.schemas import Analysis, AnswerText
from tests.fakes import FakeLLM, clear, outage, unanswerable

KEY = "secret-key-for-tests"


class FakeGemini:
    """Replies with each (status code, text) in turn, repeating the last one."""

    def __init__(self):
        self.replies: list[tuple[int, str]] = [(200, '{"answer": "Hello"}')]
        self.delay = 0.0
        self.slow_requests = 99  # how many of the first requests are delayed
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                index = min(len(outer.requests), len(outer.replies)) - 1
                code, text = outer.replies[index]
                if len(outer.requests) <= outer.slow_requests:
                    time.sleep(outer.delay)
                step = {"type": "model_output", "content": [{"type": "text", "text": text}]}
                reply = {"id": "1", "model": "m", "status": "completed", "steps": [step]}
                if code != 200:
                    reply = {"error": {"code": code, "message": text, "status": "ERROR"}}
                data = json.dumps(reply).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # The client gave up waiting, as the timeout test intends.

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def gemini():
    fake = FakeGemini()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def client(gemini, **options) -> GeminiLLM:
    options = {"timeout_seconds": 5, "max_attempts": 2} | options
    return GeminiLLM(SecretStr(KEY), "gemini-test", base_url=gemini.url, **options)


def test_request_and_validated_reply(gemini):
    reply = client(gemini).generate("Be brief.", "Say hello.", AnswerText)
    assert reply == AnswerText(answer="Hello")
    [request] = gemini.requests
    assert request["model"] == "gemini-test"
    assert request["system_instruction"] == "Be brief."
    assert request["input"] == "Say hello."
    assert request["store"] is False
    assert request["generation_config"] == {"thinking_level": "medium"}
    assert request["response_format"]["schema"]["required"] == ["answer"]


def test_a_temporary_error_is_retried(gemini):
    gemini.replies = [(503, "busy"), (200, '{"answer": "Hello"}')]
    assert client(gemini).generate("s", "p", AnswerText).answer == "Hello"
    assert len(gemini.requests) == 2


def test_retries_are_limited(gemini):
    gemini.replies = [(503, "busy")]
    with pytest.raises(LLMError):
        client(gemini).generate("s", "p", AnswerText)
    assert len(gemini.requests) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_a_permanent_error_is_not_retried(gemini, code, caplog):
    gemini.replies = [(code, "no")]
    with pytest.raises(LLMError):
        client(gemini).generate("s", "p", AnswerText)
    assert len(gemini.requests) == 1
    assert KEY not in caplog.text


def test_timeout(gemini):
    gemini.delay = 1.5
    with pytest.raises(LLMError):
        client(gemini, timeout_seconds=0.3, max_attempts=1).generate("s", "p", AnswerText)

    assert len(gemini.requests) == 1


def test_a_stuck_request_is_tried_again(gemini):
    gemini.delay, gemini.slow_requests = 1.5, 1
    reply = client(gemini, timeout_seconds=0.5).generate("s", "p", AnswerText)
    assert reply.answer == "Hello"
    assert len(gemini.requests) == 2


def test_timeout_retries_are_limited(gemini):
    gemini.delay = 1
    with pytest.raises(LLMError):
        client(gemini, timeout_seconds=0.3, max_attempts=2).generate("s", "p", AnswerText)
    assert len(gemini.requests) == 2


def test_no_connection(gemini):
    llm = GeminiLLM(SecretStr(KEY), "m", base_url="http://127.0.0.1:1", max_attempts=1)
    with pytest.raises(LLMError):
        llm.generate("s", "p", AnswerText)


def test_an_invalid_reply_is_requested_once_more(gemini):
    gemini.replies = [(200, "not json"), (200, '{"answer": "Hello"}')]
    assert client(gemini).generate("s", "p", AnswerText).answer == "Hello"
    gemini.requests.clear()
    gemini.replies = [(200, '{"answer": ""}')]
    with pytest.raises(LLMError):
        client(gemini).generate("s", "p", AnswerText)
    assert len(gemini.requests) == 2


def test_missing_key_is_a_clear_error(caplog):
    with pytest.raises(LLMError):
        GeminiLLM(SecretStr(""), "m").generate("s", "p", AnswerText)
    assert "GEMINI_API_KEY is not set" in caplog.text


def test_an_ambiguous_analysis_needs_a_question_and_two_to_four_options():
    option = {"label": "Revenue", "meaning": "Total sales value."}
    base = {"reasoning": "r", "status": "ambiguous", "clarifying_question": "How?"}
    Analysis.model_validate(base | {"options": [option] * 2})
    for broken in ({"options": [option]}, {"options": [option] * 5}):
        with pytest.raises(ValidationError):
            Analysis.model_validate(base | broken)
    with pytest.raises(ValidationError):
        Analysis.model_validate(base | {"clarifying_question": " ", "options": [option] * 2})


# --- The backup model ---


def test_the_backup_answers_when_the_first_model_fails_and_the_first_rests():
    now = [0.0]
    first = FakeLLM(clear(), outage(), clear())
    backup = FakeLLM(unanswerable(), unanswerable())
    llm = LLMWithBackup(first, backup, clock=lambda: now[0])

    def status():
        return llm.generate("", "", Analysis).status

    assert status() == "clear"
    assert status() == "unanswerable"
    assert status() == "unanswerable"  # straight to the backup, without waiting again
    assert len(first.calls) == 2
    now[0] = 61
    assert status() == "clear"


def test_both_models_failing_is_an_error():
    with pytest.raises(LLMError):
        LLMWithBackup(FakeLLM(outage()), FakeLLM(outage())).generate("", "", Analysis)
