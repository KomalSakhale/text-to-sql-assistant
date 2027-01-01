# Text to SQL Query AI Assistant

Ask questions about your data in plain English, by typing or speaking. The assistant asks when a
question is unclear, writes the SQL, checks it, runs it read-only, and answers with a sentence, a
chart and the SQL behind it.

**[Try the live demo](https://text-to-sql-assistant-ryij.onrender.com)**: choose **Try the demo**, no account needed. It runs on
free hosting that sleeps when nobody visits, so the first visit can take about a minute. If you see a
502 error, the site is still waking up: wait a minute and reload the page.

![The sign-in page, with an example question, its SQL and the answer](docs/images/sign-in.png)

![A question answered with a line chart](docs/images/chart-line.png)

## Results

**28 of 30 test questions answered correctly (93%), against 22 of 30 (73%) when it is not allowed to
ask questions.**

| Questions | Without asking | With asking | How often it asked |
|---|---|---|---|
| Unclear, such as "Who is our top customer?" | 4 of 12 (33%) | **10 of 12 (83%)** | 12 of 12 |
| Clear | 10 of 10 | **10 of 10** | 0 of 10 |
| Follow-ups, such as "And in 2025?" | 8 of 8 | **8 of 8** | 0 of 8 |
| **All** | 22 of 30 (73%) | **28 of 30 (93%)** | 12 of 30 |

Asking fixed 6 answers and broke none. The table is for the default model. The backup model was
more accurate, but Google's service for it was overloaded on the day of the test:

| Model | Without asking | With asking | Median time to a checked SQL query |
|---|---|---|---|
| `gemini-3.1-flash-lite` (default) | 22 of 30 | 28 of 30 (93%) | 4.4 s |
| `gemini-3.5-flash-lite` (backup) | 22 of 30 | 30 of 30 (100%) | 35.4 s, including retries |

- **How it is scored:** the returned rows are compared with those of a hand-written reference query.
  An almost right number counts as wrong.
- **The two misses** of the default model are the same mistake. For "What is our worst product?" the SQL found the right
  product, but a `LEFT JOIN` let cancelled and refunded orders into the total.
- **What to keep in mind:** this is one run of 30 questions for each model, on the demo data, so a
  difference of two questions is small. When it asks, it is told what the user meant, so it should win on unclear
  questions. The useful part is by how much, and that it never asked without need.

Every question, query and result is in [evals/reports/](evals/reports/), and the
[guide](docs/guide.md#evaluation) explains how to repeat it.

## What it does

| | |
|---|---|
| **Asks instead of guessing** | "Best product" could mean units, revenue or profit. In the demo data each gives a different product, so it asks which one you mean. |
| **Follow-up questions** | "And in 2025?" or "break that down by country" keeps the earlier measure and filters. |
| **Your own data** | CSV, Excel, JSON and SQLite files, or tables from PostgreSQL. Column types are worked out from every value. |
| **Charts and downloads** | Suitable results become a bar or line chart. Any result can be saved as CSV. |
| **Accounts and sharing** | Data is private to its owner, who can let others ask about it. |
| **Private columns** | Hidden columns never reach the AI. PostgreSQL enforces it, not the prompt. |

| It asks what you mean | It remembers the conversation |
|---|---|
| ![Clarifying question with options](docs/images/clarify.png) | ![A follow-up question](docs/images/follow-up.png) |

## How it works

```mermaid
flowchart LR
    Q[Question] --> A{Clear?}
    A -- "unclear or too broad" --> C[Ask with 2 to 4 options]
    C --> Q
    A -- "not in the data" --> N[Say so]
    A -- clear --> S[Gemini writes SQL]
    S --> V[Validator]
    V --> D[(PostgreSQL, read-only role)]
    V -- refused --> S
    D -- error --> S
    D --> R[Answer, chart and SQL]
```

A refused or failing query is repaired once. If it fails again, the assistant says so.

## Design decisions

- **SQL from an LLM is untrusted input.** A validator parses it and allows only listed syntax,
  functions and tables. Behind it, the database role can only `SELECT` from permitted columns.
  The tests attack each layer with the other one switched off.
- **Three database roles.** One runs the LLM's SQL and can only read. One saves imports and
  accounts, and never runs LLM SQL. The administrator is not used by the app.
- **Clarification is measured.** The evaluation compares the same questions with and without it,
  against hand-written reference SQL.
- **Fast by overlapping.** The SQL is written while the question is still being checked, the rows are
  shown before they are described, and a repeated question needs no AI at all.
- **Files of any size.** Imports are read in small batches, so the disk is the limit and not the
  memory.
- **An overloaded model is not an outage.** Calls have short timeouts, retries and a backup model.
- **Small on purpose.** No agent framework, no ORM and no build step. The flow is one readable file,
  [app/pipeline.py](app/pipeline.py).

**Built with** Python, FastAPI, PostgreSQL 16, Google Gemini, sqlglot, Pydantic and plain
JavaScript. 460 automated tests run against a real PostgreSQL.

## Try it

You need [Docker](https://docs.docker.com/get-started/get-docker/),
[uv](https://docs.astral.sh/uv/getting-started/installation/) and a
[Gemini API key](https://aistudio.google.com/apikey).

```
docker compose up -d --wait db
uv sync
```

Copy `.env.example` to `.env` and add your key. Then start it, open <http://localhost:8000> and
create an account.

```
uv run uvicorn app.main:app
```

The demo shop has made-up data, so you can ask straight away. The [guide](docs/guide.md) covers
the dev container, your own data, security, tests and connecting a live database.

## Limits

- An answer can be wrong. The checks prove that a query is safe, not that it is correct, so the SQL
  and the assumptions are always shown.
- Questions, visible column names, some values and result rows are sent to Google Gemini.
- It is built for one server and a few dozen tables. There is no single sign-on, second factor
  or audit log yet.
