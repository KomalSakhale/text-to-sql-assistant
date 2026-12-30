# Text to SQL AI Assistant

Ask a PostgreSQL database a question in plain English. The assistant works out what you
mean, asks if it is not sure, writes the SQL, checks it, runs it read-only, and answers in
plain English.

> **Before you use it with real data:** the database schema, your questions and the result
> rows are sent to Google Gemini. The API has no login, so do not expose it to a network as
> it is. See [Security and privacy](#security-and-privacy).

## Set up

You need a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).

### With a dev container (recommended)

You need VS Code, Docker, and the Dev Containers extension. GitHub Codespaces also works.

1. Open the folder in VS Code and choose **Reopen in Container**. This starts Python and
   PostgreSQL, installs the packages and creates `.env`.
2. Put your key in `.env`: `GEMINI_API_KEY=...`
3. Press **F5** (Run the API) and open <http://localhost:8000>.

### Without a dev container

You need Docker and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```
docker compose up -d --wait
uv sync
```

Copy `.env.example` to `.env`, add your key, then press **F5** in VS Code or run:

```
uv run uvicorn app.main:app
```

Developers can try the API at <http://localhost:8000/docs>.

### If something does not work

| What you see | What to do |
|---|---|
| "The AI service is not available" | Check `GEMINI_API_KEY` in `.env`, then restart the app. The server log has the details. |
| "I cannot reach the database" | Run `docker compose up -d --wait`. |
| A change in `db/init/` has no effect | Those files run only once. `docker compose down -v` deletes the demo database, and the next start recreates it. |

## How it works

```
question -> analysis -> ambiguous?  ask one question with 2 to 4 options, and stop
                     -> unanswerable?  say so
                     -> clear -> write SQL -> validate -> run read-only -> explain the rows
                                     ^            |            |
                                     +--- one repair attempt --+
```

The server keeps nothing between requests. The page sends the original question again with
each clarification added. After two rounds the assistant stops asking, picks a sensible
meaning, and says what it assumed.

### Example: why it asks

"Best" has three meanings in the demo data, and each one gives a different product.

```
POST /ask
{"question": "Show me the best performing product."}

{"status": "needs_clarification",
 "question": "How should I measure best?",
 "options": [{"label": "Units sold", "meaning": "..."},
             {"label": "Revenue",    "meaning": "..."},
             {"label": "Profit",     "meaning": "..."}]}
```

```
POST /ask
{"question": "Show me the best performing product.",
 "clarifications": [{"question": "How should I measure best?", "answer": "Revenue"}]}

{"status": "answered", "answer": "...", "sql": "SELECT ...", "assumptions": [],
 "columns": ["product", "revenue"], "rows": [["Laptop Pro 14", 183646.875]],
 "truncated": false}
```

| Answer | Correct product |
|---|---|
| Units sold | USB-C Cable |
| Revenue | Laptop Pro 14 |
| Profit | Noise-Cancelling Headphones |

The exact wording and column names vary, because an LLM writes them.

### Where things are

| File | Purpose |
|---|---|
| `app/pipeline.py` | The flow above |
| `app/prompts.py` | All LLM instructions and the business rules |
| `app/validator.py` | Which SQL is allowed |
| `app/database.py` | Connections, schema description, running queries |
| `app/llm.py` | The Gemini client |
| `app/static/` | The chat screen, with no build step |
| `db/init/` | Demo schema, data and the read-only role |

## Security and privacy

All SQL from the LLM is treated as untrusted. These layers are independent:

1. **Validator.** It parses the SQL with sqlglot and allows one query made only of listed
   syntax, functions and tables. Anything else is refused. The SQL that runs is rebuilt from
   the checked parse tree.
2. **Database role.** The app connects as `assistant_ro`, which can `SELECT` from the
   permitted tables and nothing else. This is the real boundary. The tests prove that it holds
   with the validator switched off.
3. **Each query** runs in a read-only transaction with a 5 second limit, and returns at most
   200 rows.
4. **The page** inserts everything as text and loads nothing from other sites. The key stays
   on the server.

What you should know:

- **Data goes to Google.** Each question sends the schema, the question and up to 200 result
  rows. The app asks Google not to store the requests (`store=False`). Google's pricing page
  says that on the free tier, content is used to improve its products, so use the paid tier
  for anything private.
- **There is no login and no rate limit.** Anyone who can reach the port can query the
  permitted tables and spend your Gemini quota. The app listens on this computer only. Add
  authentication and HTTPS before you change that.
- **A permitted table is fully readable.** To hide a column, grant access to a view that
  leaves it out, and list the view in place of the table.
- **An answer can be wrong.** The checks prove that a query is safe, not that it is correct.
  "How I got this" shows the assumptions and the SQL.
- The passwords in `.env.example` are for the local demo only.

## Tests

The tests use a real PostgreSQL and a fake LLM, so they need the database but no key.

```
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

## Evaluation

This runs each question twice, without and with the clarification layer, and compares the
returned rows with a hand-written reference query.

```
uv run python -m evals.run_eval --limit 3     # cheap trial
uv run python -m evals.run_eval --repeats 3   # LLM output varies, so repeat for real numbers
```

It makes real Gemini calls. A full run of all 22 cases makes about 80 or more. The summary
appears on screen, and a JSON file with both SQL queries for each case goes to
`evals/results/`. If Gemini or the database fails, the run stops and nothing is scored.

**How to read the result.** The comparison is biased by design. For ambiguous questions the
clarification run is told what the user meant, and the other run has to guess, so
clarification should win there. The useful findings are:

- how much it wins by
- how often it asks about the clear questions, which need no asking
- whether it breaks any answer that was right without it

The dataset is small and matches the demo database, so the numbers do not predict accuracy
on your data. Write cases for your own database in `evals/dataset.json`.

## Connect a different database

1. **Create a read-only role**, following `db/init/03_read_only_role.sql`. Never connect as an
   owner or superuser.
2. **Set `DATABASE_URL` and `ALLOWED_TABLES`** in `.env`. Tables must be in the `public`
   schema. In the dev container, change `DATABASE_URL` in `.devcontainer/docker-compose.yml`.
3. **Replace `BUSINESS_RULES`** in `app/prompts.py` with your own definitions.
4. **Add column comments** in the database wherever a meaning is not obvious. The LLM reads
   them.
5. **Change the example questions** and wording in `app/static/index.html`.
6. **Replace `evals/dataset.json`** and `tests/test_demo_data.py`, and update the tests that
   use demo table names.

The whole schema goes into every prompt. That works well for a few dozen tables. Beyond
that, you would need to select the relevant tables first.

## Settings

Every setting is in `.env.example`. The model is `gemini-helium`, which Google listed as its
stable default general-purpose model in December 2026, when `gemini-3.8-flash` was already
described as previous-generation. Change `GEMINI_MODEL` to use another one, and run the
evaluation again when you do.

The demo orders run from January 2025 to December 2026, so "last month" finds nothing once
that period has passed.
