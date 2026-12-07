# Claims BI agent

Ask a business question about the supplied DuckDB claims database and specify the date from which to answer it. The agent returns the figures, the SQL it executed, its workflow steps and elapsed time. The [technical report](claims-bi-report.pdf) explains the business definitions, independent validation and answers to the ten assignment questions.

## Set up

Use Python 3.12. From this directory, create and activate a virtual environment.

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
```

**macOS or Linux**

```sh
python3.12 -m venv .venv
. .venv/bin/activate
cp .env.example .env
```

Install the dependencies in the activated environment.

```sh
python -m pip install -r requirements.txt
```

Open `.env` and set `CLAIMS_DB` to the absolute path of the supplied DuckDB file. For natural-language questions, enter your own `OPENAI_API_KEY`. The report uses `gpt-5.4-2026-03-05` at low reasoning effort. To reproduce that configuration, keep the model and effort shown in `.env.example`.

Set `OPENAI_MODEL` to a model your account can access. The default service is the OpenAI Responses API. To substitute another service, set `OPENAI_BASE_URL` to its HTTPS endpoint and use that service's credential. A local service can use loopback HTTP. The service must support Responses API function tools and multi-turn tool calls. Set `OPENAI_REASONING_EFFORT` to an effort the model accepts, or use `omit` to leave out reasoning-specific request fields. Shell environment variables take precedence over `.env`. Direct SQL and local privacy decisions run without a model key.

Model calls allow 180 seconds of network inactivity by default. Adjust `OPENAI_TIMEOUT_SECONDS` for slower deployments. The default output allowance is 4,096 tokens, rising to 8,192 at high or extra-high effort. `OPENAI_MAX_OUTPUT_TOKENS` overrides it. The planner can make one correction, so a full command can take longer than one model call.

SQL execution has a separate 60-second timeout. The result limit defaults to 1,000 rows and also sets the largest requested rank. The database rejects an oversized result before returning rows. The SQL deadline, row and column limits, query length, expression count and DuckDB memory allocation can be adjusted in `.env.example` by copying the settings into `.env`. Reads remain limited to the permitted claims fields at every setting.

## Run a question

```sh
python run_agent.py --question "How many claims did we reject last quarter?" --as-of 2026-11-30
```

The reference date controls which claim revisions are visible and how relative periods are resolved. In this example, the agent counts distinct claims with a rejection recorded from July through September 2026, including claims later approved. Supply the appropriate reference date when changing databases.

The command prints one JSON object. Read `answer` for the business result, `sql` for every executed lookup and calculation in order, `path` for the steps taken and `elapsed_ms` for application time in milliseconds. A local privacy decision returns a text response and an empty SQL list. For an offline visual report, add `--format dashboard` to an analytical question. The response identifies the generated file.

## Run SQL directly

```sh
python run_sql.py --sql "SELECT COUNT(*) AS n FROM claim"
```

This command counts stored rows, including revisions. Business questions count claims according to the population and dates in the question. Both commands use the same read-only SQL executor. The direct SQL command runs locally without a model key. It returns `ok`, `columns` and `rows` on success, or `ok` and `error` when a query is denied or fails.

## Questions for the data owner

The agent counts distinct claims when reporting visits. Can one encounter generate several claims, and is there an encounter identifier to link them? It treats each exchange rate as local currency units per SGD and converts the submitted amount before aggregation. Is that the rate convention for every currency, and is there a separate ledger for amounts actually paid?

A rejection remains part of the activity history if a later decision approves the claim. Approved financial totals use the latest status visible at the reference date and default to the approval date for grouping. Should a historical finance report instead use the status known at each month end?

## Inspect a trace

OpenTelemetry writes one local JSONL trace per command to `.work/traces/` by default. Set `CLAIMS_TRACE_DIR` to change the directory. The spans record stage timings, outcomes and available usage counts. Questions, prompts, SQL text and result rows are excluded from traces. You can read the trace files offline.
