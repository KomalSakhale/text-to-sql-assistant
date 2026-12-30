"""Gemini client behind a small interface that tests can fake."""

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, SecretStr, ValidationError

logger = logging.getLogger(__name__)

Output = TypeVar("Output", bound=BaseModel)

# A reply that does not match the model is requested once more, then given up on.
MAX_OUTPUT_ATTEMPTS = 2


class LLMError(Exception):
    """The LLM could not be used. Details are logged, never shown to users."""


class LLM(Protocol):
    def generate(self, system: str, prompt: str, output: type[Output]) -> Output:
        """Return a validated instance of `output`, or raise LLMError."""
        ...


# After a failure, questions go straight to the backup for this long.
REST_SECONDS = 60


class LLMWithBackup:
    """Uses the backup model when the first one fails, so that one overloaded model is no outage."""

    def __init__(
        self, first: LLM, backup: LLM, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._first = first
        self._backup = backup
        self._clock = clock
        self._resting_until = float("-inf")

    def generate(self, system: str, prompt: str, output: type[Output]) -> Output:
        if self._clock() >= self._resting_until:
            try:
                return self._first.generate(system, prompt, output)
            except LLMError as error:
                logger.warning("Using the backup model: %s", error)
                self._resting_until = self._clock() + REST_SECONDS
        return self._backup.generate(system, prompt, output)


class GeminiLLM:
    def __init__(
        self,
        api_key: SecretStr,
        model: str,
        *,
        thinking_level: str = "medium",
        timeout_seconds: float = 15,
        max_attempts: int = 3,
        base_url: str | None = None,
    ) -> None:
        self._model = model
        self._thinking_level = thinking_level
        self._max_attempts = max_attempts
        self._client: genai.Client | None = None
        key = api_key.get_secret_value().strip()
        if key:
            self._client = genai.Client(
                api_key=key,
                http_options=types.HttpOptions(
                    base_url=base_url,
                    timeout=int(timeout_seconds * 1000),
                    # The SDK waits longer after each failed try.
                    retry_options=types.HttpRetryOptions(
                        attempts=max_attempts, initial_delay=1, max_delay=8
                    ),
                ),
            )

    def generate(self, system: str, prompt: str, output: type[Output]) -> Output:
        if self._client is None:
            logger.error("GEMINI_API_KEY is not set. Add it to .env and restart the app.")
            raise LLMError("GEMINI_API_KEY is not set")

        for _ in range(MAX_OUTPUT_ATTEMPTS):
            interaction = self._request(self._client, system, prompt, output)
            try:
                return output.model_validate_json(interaction.output_text or "")
            except ValidationError as error:
                logger.warning(
                    "Gemini returned an invalid %s (status %s): %s",
                    output.__name__,
                    interaction.status,
                    error.errors(include_input=False, include_url=False),
                )
        raise LLMError(f"Gemini did not return a valid {output.__name__}")

    def _request(
        self, client: genai.Client, system: str, prompt: str, output: type[BaseModel]
    ) -> Any:
        """Send one request. The SDK retries busy errors, but not timeouts, so we do.

        Most calls take a few seconds and a few get stuck, so a new try beats a long wait.
        """
        for attempt in range(1, self._max_attempts + 1):
            try:
                return client.interactions.create(
                    model=self._model,
                    system_instruction=system,
                    input=prompt,
                    generation_config={"thinking_level": self._thinking_level},
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": output.model_json_schema(),
                    },
                    # By default Google keeps every request for later turns. We need none.
                    store=False,
                )
            except Exception as error:
                # The Interactions API raises its own error classes, which the SDK does not
                # export publicly, so they are recognised by name and by where they come from.
                timed_out = (
                    isinstance(error, httpx.TimeoutException)
                    or type(error).__name__ == "APITimeoutError"
                )
                if timed_out and attempt < self._max_attempts:
                    logger.warning("Gemini timed out on try %s. Trying again.", attempt)
                    continue
                from_sdk = type(error).__module__.startswith("google.genai.")
                if from_sdk or isinstance(error, (errors.APIError, httpx.HTTPError)):
                    raise self._failure(error) from error
                raise
        raise AssertionError("unreachable: every try returns or raises")

    @staticmethod
    def _failure(error: Exception) -> LLMError:
        logger.error("Gemini request failed: %s: %s", type(error).__name__, error)
        return LLMError(f"Gemini request failed: {type(error).__name__}")
