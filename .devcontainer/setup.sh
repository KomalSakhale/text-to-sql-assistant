#!/usr/bin/env bash
set -euo pipefail

pip install --user --quiet uv
export PATH="$HOME/.local/bin:$PATH"

[ -f .env ] || cp .env.example .env
uv sync --locked
