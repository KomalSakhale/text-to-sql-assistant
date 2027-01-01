"""Reads uploads in a separate process with a memory and time limit.

A small file can unpack to gigabytes. Here that stops one import, and not the whole site. The
process gets no settings either, so it holds no key and no database password.

It first sends what the tables look like, and then their rows, a batch at a time, while they are
being saved. So neither side ever holds a whole table.
"""

import os
import pickle
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from threading import BoundedSemaphore, Timer
from typing import IO, Any

from app.importers import (
    ImportProblem,
    PreparedTable,
    RawTable,
    prepare,
    read_files,
    read_postgres,
)

TASKS: dict[str, Callable[..., list[RawTable]]] = {
    "files": read_files,
    "postgres": read_postgres,
}
TOO_LARGE = "That data is too large or too complex for this site. Try a smaller part of it."

# The memory limit is for one import. Without it, a few at once still leave room for questions.
one_at_a_time = BoundedSemaphore(1)
a_few_at_a_time = BoundedSemaphore(3)


@contextmanager
def read(
    task: str,
    *arguments: Any,
    reserved: Collection[str],
    max_rows: int = 0,
    memory_mb: int = 0,
    max_seconds: float = 3600,
    **options: Any,
) -> Iterator[list[PreparedTable]]:
    """Run one of TASKS. Read the data of the tables in their order, before leaving the block.

    Without a memory limit it runs right here, which is simpler.
    """
    turn = one_at_a_time if memory_mb else a_few_at_a_time
    if not turn.acquire(timeout=30):
        raise ImportProblem("The site is busy with other imports. Please try again in a minute.")
    try:
        if memory_mb:
            request = (memory_mb, task, arguments, options, set(reserved), max_rows)
            with _separate_process(request, max_seconds) as tables:
                yield tables
        else:
            yield prepare(TASKS[task](*arguments, **options), reserved, max_rows)
    finally:
        turn.release()


@contextmanager
def _separate_process(request: tuple, max_seconds: float) -> Iterator[list[PreparedTable]]:
    process = subprocess.Popen(
        [sys.executable, "-m", "app.sandbox"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=Path(__file__).parent.parent,
        env={name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ},
    )
    timer = Timer(max_seconds, process.kill)
    timer.start()
    try:
        with suppress(OSError):  # it has already stopped, which the next lines notice
            process.stdin.write(pickle.dumps(request))
            process.stdin.close()
        # Safe to unpickle: the other side is this file, which only passes on plain values.
        problem, tables = pickle.loads(_receive(process.stdout))  # noqa: S301
        if problem:
            raise ImportProblem(problem)
        yield [replace(table, data=_receive_all(process.stdout)) for table in tables]
    finally:
        timer.cancel()
        process.kill()
        process.wait()
        process.stdout.close()


# Each message is its length in 8 bytes, and then its content. An empty one ends a table.


def _send(stream: IO[bytes], message: bytes) -> None:
    stream.write(len(message).to_bytes(8, "big"))
    stream.write(message)


def _receive(stream: IO[bytes]) -> bytes:
    length = stream.read(8)
    message = stream.read(int.from_bytes(length, "big"))
    if len(length) < 8 or len(message) < int.from_bytes(length, "big"):
        raise ImportProblem(TOO_LARGE)  # the process was stopped by one of its limits
    return message


def _receive_all(stream: IO[bytes]) -> Iterator[bytes]:
    while message := _receive(stream):
        yield message


def main() -> None:
    memory_mb, task, arguments, options, reserved, max_rows = pickle.load(  # noqa: S301
        sys.stdin.buffer
    )
    if sys.platform != "win32":
        import resource

        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
        os.nice(10)  # questions from other people go first
    output = sys.stdout.buffer
    try:
        tables = prepare(TASKS[task](*arguments, **options), reserved, max_rows)
    except ImportProblem as error:
        _send(output, pickle.dumps((str(error), [])))
        return
    _send(output, pickle.dumps(("", [replace(table, data=()) for table in tables])))
    for table in tables:
        for rows in table.data:
            _send(output, rows)
        _send(output, b"")


if __name__ == "__main__":
    main()
