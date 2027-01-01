# Guide

How to set up, use, change and test the assistant. For an overview, see the
[README](../README.md).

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
docker compose up -d --wait db
uv sync
```

Copy `.env.example` to `.env`, add your key, then press **F5** in VS Code or run:

```
uv run uvicorn app.main:app
```

Create an account on the first page. The first account also takes over any data that was
imported before accounts existed.

Developers can try the API at <http://localhost:8000/docs>.

### If something does not work

| What you see | What to do |
|---|---|
| "The AI service is not available" | Check `GEMINI_API_KEY` in `.env`, then restart the app. The server log has the details. |
| "I cannot reach the database" | Run `docker compose up -d --wait db`. If you upgraded, see [Upgrading](#upgrading-an-existing-database). |
| A change in `db/init/` has no effect | Those files run only once. `docker compose down -v` deletes the demo database, and the next start recreates it. |

## Use your own data

Choose **Add data** and drop in one or more files. Files added together form one dataset, so a
question can combine them. Then check the preview, and ask.

| Kind | What happens |
|---|---|
| CSV, TSV, TXT | The separator, the text encoding and title lines above the header are detected. |
| Excel (.xlsx, .xls, .xlsb, .ods) | Each sheet becomes a table. |
| JSON, JSON Lines | A list of records becomes a table. Nested values become columns. |
| SQLite (.db, .sqlite) | Each table is copied, with its links to other tables. |
| PostgreSQL | The tables of one schema are copied once. The password is not saved. |

For MySQL, SQL Server, Google Sheets and others, export the tables as CSV first.

- **Types are worked out from every value.** A column that does not fit completely stays text,
  so nothing is lost. Codes such as 007 stay text.
- **Unclear choices are shown under "Please check".** For example, 01/02/2026 is read as day
  first unless another date in the column rules that out.
- **It is a copy.** If your file changes, import it again.
- **To delete a dataset**, use the bin beside it on the left. Deleting the demo
  data only hides it in your browser, and **Show Demo shop again** brings it back. It also returns
  when you have no other data.
- **"Tell the assistant about this data"** in View data is the best way to get better answers.
  Say what a column means, its unit, or how you calculate a figure.
- **Size:** there is no fixed limit on files or rows. An import can be as large as the space that
  `MAX_DATABASE_MB` leaves, 20 GB at first. Set it to what your disk can hold. Files are read in
  small batches, so a large one needs disk space (about twice its size while importing) and not
  memory. Measured: 100 MB with 1.4 million rows took 31 seconds on one processor core, using less
  than 512 MB of memory.
- **Excel files are opened whole**, and so are JSON files that hold several lists in one object. For
  very large data, use CSV, JSON Lines or SQLite. Excel itself stops at 1,048,576 rows a sheet.

### Who can see it

- **Your data is private.** Only you see a dataset, until you tick "Let every account on this
  site ask questions about it" in View data. Others can then ask, but not change or delete it.
- **Private columns** are hidden from the AI, from the preview and from the people you share with.
  Columns with names such as email or phone start as private. Tick others, such as salary,
  yourself.

### Forgotten passwords

- **Creating an account shows a recovery code once.** With it, **Forgot your password?** on the
  sign-in page accepts a new password. Each code works once, and you get a new one.
- **Choose your user name at the bottom left** to change your password or make a new code. Accounts
  from before this existed have none, and see **Set up password recovery**.
- **The site needs no email address**, so it holds none that could leak. If someone loses both the
  password and the code, whoever runs the site can make a new code:
  `uv run python scripts/new_recovery_code.py USERNAME` (add `--hosted` for the site online).

### Upgrading an existing database

The scripts in `db/init/` run only when the database is first created. To add what is new to an
existing one, run these. They keep your data and are safe to repeat.

```
docker compose exec db psql -U postgres -d shop -f /docker-entrypoint-initdb.d/04_import_role.sql
docker compose exec db psql -U postgres -d shop -f /docker-entrypoint-initdb.d/05_accounts.sql
```

## Speak instead of typing

Click the microphone beside the question box and speak. Check the words, then press **Send**.
You can answer a clarifying question the same way. It uses the speech recognition of the
browser, so it needs Chrome or Edge, and the browser may send the sound to its own speech
service. This app never receives the sound.

## Follow-ups, charts and downloads

- **Follow-ups:** after an answer, ask "and in 2025?" or "break that down by country". The last
  three answered questions are sent along. **New chat** forgets them.
- **Charts:** a result with one label and one number for each row is drawn as bars, or as a line
  when the labels are dates. Other results stay a table.
- **Download CSV** saves the rows on the screen, at most 200.

## What makes it fast

- **Two calls at once.** The SQL is written while the question is still being checked. It only runs
  if the question is clear. An unclear question wastes one call, and `WRITE_SQL_AHEAD=false`
  switches this off.
- **Rows first.** The table and chart appear as soon as the query has run. The sentence follows.
- **Repeated questions are instant.** Gemini's replies are remembered until the app restarts. The
  query itself always runs again, so the numbers are current. A new day, other rules or other data
  count as a new question.

Measured with Gemini in January 2027, on two questions about the demo data, once each:

| | Before | Now | Asked again |
|---|---|---|---|
| Table on the screen | 2.9 to 5.1 s | 1.6 to 1.8 s | 0.03 s |
| Whole answer | 4.1 to 6.4 s | 2.6 to 3.2 s | 0.03 s |

Google's free tier allows 15 calls a minute for the default model, which is about 5 new questions a
minute for everybody together. After that, answers wait or come from the backup model. A key with
billing removes that limit.

## How it works

```
question -> analysis -> ambiguous or very broad?  ask one question with 2 to 4 options, and stop
                     -> unanswerable?  say so
                     -> clear -> write SQL -> validate -> run read-only -> explain the rows
                                     ^            |            |
                                     +--- one repair attempt --+
```

The server keeps no chats. The page sends the original question again with each clarification
added, and the last three answered questions. After two rounds the assistant stops asking, picks a sensible
meaning, and says what it assumed. A broad question such as "Tell me about sales" is first asked
which area it is about. A question that is already clear is answered without asking.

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
| `app/importers.py` | Reads files and works out column types |
| `app/datasets.py` | Saves imported data, sharing and private columns |
| `app/accounts.py` | Accounts and sign-ins |
| `app/limits.py` | Limits on questions and password guesses |
| `app/storage.py` | The connection that writes |
| `app/database.py` | Connections, schema description, running queries |
| `app/llm.py` | The Gemini client, with retries and a backup model |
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
3. **Separate datasets.** Each one lives in its own PostgreSQL schema, and a question can only
   reach the one you chose. A second role, `assistant_import`, saves the data. It cannot see the
   demo tables, and never runs SQL written by the LLM.
4. **Private columns.** The assistant's role gets `SELECT` on the visible columns only, so
   PostgreSQL itself refuses a query that touches a private one. The LLM is not told that they exist.
5. **Accounts.** Passwords are stored as scrypt hashes, and session tokens and recovery codes as
   SHA-256 hashes. The cookie is HttpOnly and SameSite=Strict. Ten wrong passwords or codes lock
   that name for 15 minutes, from that address. A new password signs out every other browser. The
   role that runs the LLM's SQL cannot read any of this.
6. **Each query** runs in a read-only transaction with a 15 second limit, and returns at most
   200 rows.
7. **Rows belong to one dataset.** PostgreSQL shows the rows of an imported table only to a
   question about that dataset. This is a second wall between accounts, behind the validator.
8. **Uploads** are read in a separate process with a memory and time limit (`IMPORT_MEMORY_MB`) and
   without any keys, so a file that unpacks to gigabytes stops only itself. Requests that are too
   large are cut off, whatever their headers claim.
9. **The page** inserts everything as text and loads nothing from other sites. The key stays
   on the server.

What you should know:

- **Data goes to Google.** Each question sends the visible part of the schema, the values of columns
  that hold only a few different ones, the last three questions with their answers, and up to 200
  result rows. Private columns are never sent. The app asks Google not to store the requests (`store=False`). Google's pricing page
  says that on the free tier, content is used to improve its products, so use the paid tier
  for anything private.
- **Imported data stays in your PostgreSQL** until you delete it in View data.
- **Before you put it online:** serve it over HTTPS, set `SECURE_COOKIE=true`, change every
  password in `.env`, and set `ALLOW_SIGN_UP=false` once your team has accounts. If strangers may
  join, use the limits in `render.yaml`. The counts are
  kept in memory, so run one server process or move them to a shared store.
- **There is no single sign-on, no second factor and no audit log**, and nobody outside the project
  has tested its security.
- **A permitted demo table is fully readable.** To hide a column there, grant access to a view that
  leaves it out, and list the view in place of the table.
- **An answer can be wrong.** The checks prove that a query is safe, not that it is correct.
  "How I got this" shows the assumptions and the SQL.
- The passwords in `.env.example` are for the local demo only.

## Tests

The tests use a real PostgreSQL and a fake LLM, so they need a database but no key. They have
their own, `db-test`, which is kept in memory, so they never touch your accounts or data.

```
docker compose up -d --wait db-test
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

## Evaluation

This runs each question twice, without and with the clarification layer, and compares the
returned rows with a hand-written reference query.

```
uv run python -m evals.run_eval --limit 3     # cheap trial
uv run python -m evals.run_eval --retries 6   # everything, waiting when Gemini is overloaded
uv run python -m evals.run_eval --repeats 3   # LLM output varies, so repeat for firmer numbers
```

It makes real Gemini calls. A full run of all 30 cases makes about 100 or more. The summary
appears on screen, and a JSON file with both SQL queries for each case goes to
`evals/results/`. The published runs are in [evals/reports/](../evals/reports/). The backup
model is not used, so a score belongs to one model. If Gemini still fails after the retries, or
the database does, the run stops and nothing is scored.

**How to read the result.** The comparison is biased by design. For ambiguous questions the
clarification run is told what the user meant, and the other run has to guess, so
clarification should win there. The useful findings are:

- how much it wins by
- how often it asks about the clear and follow-up questions, which need no asking
- whether it breaks any answer that was right without it

The dataset is small and matches the demo database, so the numbers do not predict accuracy
on your data. Write cases for your own database in `evals/dataset.json`.

## Put it online

This puts a public demo on two free services: [Neon](https://neon.com) keeps the database and
[Render](https://render.com) runs the app. Visitors choose **Try the demo** and need no account.
They can ask about the demo shop, and cannot add or change anything. To try their own data, they
create an account.

1. **Create a Neon project** with PostgreSQL 16 or 18 in Singapore. Choose **Connect** and copy the
   connection string into `.env` as `HOSTED_ADMIN_URL=...`.
2. **Prepare the database.** This creates the demo data and the two roles, and writes three
   values to `.env.hosted`.

   ```
   docker compose up -d --wait db
   uv run python scripts/setup_hosted_db.py
   ```

3. **Create the app.** In Render, choose **New**, **Blueprint** and this repository, and paste the
   three values from `.env.hosted`. `render.yaml` has the other settings.
4. **Open the site and create your account.**

**Updates.** Render deploys each push to `main` once the GitHub checks have passed. Only a change to
`render.yaml` is applied straight away, so run the tests yourself before you push one. If a change
touches `04_import_role.sql` or `05_accounts.sql`, run the script in step 2 again before you push.
It keeps accounts and data.

**Sleep.** The free server sleeps after 15 minutes without visitors. It then needs about a minute to
start, and can answer with a 502 error until it is ready. Render's paid plan does not sleep. A free
monitoring service, such as UptimeRobot, that opens the site every 10 minutes also keeps it awake,
with these limits:

- Let it open `/`, not `/health`. `/health` uses the database, which would then never sleep and
  would use up its free hours.
- One service that is always awake uses about 744 of Render's 750 free hours a month, so there is no
  room for a second one.

**Limits.** `render.yaml` sets these:

| | Guests | Accounts |
|---|---|---|
| Questions for each | 15 an hour | 20 an hour |
| Questions for all together | 150 a day | 150 a day |
| Questions from one address | 40 an hour, together with accounts | 40 an hour |
| Own data | none | 3 datasets of up to 100 MB |

- Imports stop when the whole database reaches 800 MB, because Neon's free plan holds 1 GB.
- The free processor is slow, so a 100 MB file can take many minutes there.
- Accounts cannot share data, because strangers could then put anything in front of your visitors.
- Data can only be copied from databases on the internet, not from private addresses.
- A restart sets the question counts back to zero, so use a Gemini key without billing.
- To allow no new accounts, set `ALLOW_SIGN_UP` to `"false"` there.

### For a company

The free services are for a demo. For real use, change these. Prices are from January 2027.

| What | Why | Setting |
|---|---|---|
| A paid Render plan, from $7 a month | It never sleeps, so the site opens at once. 2 GB of memory and a whole processor ($25) suit large files. | `plan` in `render.yaml`, and a higher `IMPORT_MEMORY_MB` |
| A paid Neon plan, $0.35 per GB a month plus computing time | Storage has no fixed limit, and sleeping can be switched off. | `MAX_DATABASE_MB`, and `IMPORT_MAX_MB` set to `0` |
| A Gemini key with billing | No limit of 15 calls a minute, and Google does not use the content to improve its products. | `GEMINI_API_KEY`, and higher question limits |

Or run it on your own server with Docker, where only the disk limits the data. For data of many GB
that already lives in a PostgreSQL database, connect to it instead of copying it, as below.

## Replace the demo with a live database

To copy tables, use **Add data**. Follow these steps to query a PostgreSQL database directly, so
that answers always use its current data.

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

Every setting is in `.env.example`. The model is `gemini-3.1-flash-lite`, because it answered
in about 4 seconds when the evaluation was run in December 2026. `gemini-3.5-flash-lite` was more
accurate but overloaded, and took about 35. Change `GEMINI_MODEL` to use
another one, and run the evaluation again when you do. `GEMINI_BACKUP_MODEL` answers when the
first one fails.

The demo orders run from January 2025 to December 2026, so "last month" finds nothing once
that period has passed.
