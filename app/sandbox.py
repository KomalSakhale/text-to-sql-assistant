"""Reads uploads in a separate process with a memory and time limit.

A small file can unpack to gigabytes. Here that stops one import, and not the whole site. The
process gets no settings either, so it holds no key and no database password.
"""

import os
import pickle
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

from app.importers import ImportProblem, RawTable, read_files, read_postgres

TASKS: dict[str, Callable[..., list[RawTable]]] = {
    "files": read_files,
    "postgres": read_postgres,
}
MAX_SECONDS = 60
MAX_REPLY = 48 * 1024 * 1024
TOO_LARGE = "That data is too large or too complex for this site. Try a smaller part of it."

one_at_a_time = Lock()


def read(task: str, *arguments: Any, memory_mb: int = 0, **options: Any) -> list[RawTable]:
    """Run one of TASKS. Without a memory limit it runs right here, which is simpler and faster."""
    if not memory_mb:
        return TASKS[task](*arguments, **options)
    if not one_at_a_time.acquire(timeout=30):
        raise ImportProblem("The site is busy with other imports. Please try again in a minute.")
    try:
        done = subprocess.run(
            [sys.executable, "-m", "app.sandbox"],
            input=pickle.dumps((memory_mb, task, arguments, options)),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=Path(__file__).parent.parent,
            env={name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ},
            timeout=MAX_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ImportProblem(TOO_LARGE) from error
    finally:
        one_at_a_time.release()
    if done.returncode != 0:
        raise ImportProblem(TOO_LARGE)
    # Safe to unpickle: the other side is this file, which only passes on plain values.
    problem, tables = pickle.loads(done.stdout)  # noqa: S301
    if problem:
        raise ImportProblem(problem)
    return tables


def main() -> None:
    memory_mb, task, arguments, options = pickle.load(sys.stdin.buffer)  # noqa: S301
    if sys.platform != "win32":
        import resource

        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
    try:
        reply = pickle.dumps(("", TASKS[task](*arguments, **options)))
        if len(reply) > MAX_REPLY:
            reply = pickle.dumps((TOO_LARGE, []))
    except ImportProblem as error:
        reply = pickle.dumps((str(error), []))
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
