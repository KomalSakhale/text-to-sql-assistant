FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /srv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

# The packages come first, so that a change in the code does not install them again.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

COPY app ./app
# Python saves compiled files to start faster. The user below may not write them, so without this
# everything would be compiled again at every start, which is slow on a small server.
RUN .venv/bin/python -m compileall -q /usr/local/lib/python3.13 app
RUN useradd --system assistant
USER assistant

# The host chooses the port.
CMD ["sh", "-c", "exec .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
