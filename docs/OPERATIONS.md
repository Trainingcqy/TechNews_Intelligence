# Development and Operations

This document covers environment variables, local development, deployment, and ingestion operations. For the system design, see [Architecture](ARCHITECTURE.md).

## Environment variables

Local machines and the server both use `.env` at the repository root, with the same variable names, copied from the template:

```bash
cp .env.example .env
```

The entry points in `app/` and `python -m ingest` read `.env` through `load_env()`, and variables already set in the shell take precedence over the file. The `python -m eval` commands that connect to the database or call the synthesis model read it as well, and `--db` takes precedence over `DB_NAME`. Smoke scripts can name another file with `--env-file`. The scripts in `scripts/db/` read `DB_USER` and `DB_NAME` from it, also preferring values from the shell.

Containers on the server have no `.env` file. Compose reads `.env` in its own directory and passes the variables listed under each service's `environment` into the container.

The template lists secrets, plus the accounts, addresses, and paths that vary by deployment and have no general default. Variables used only on the server are commented out in the template.

| Variable | Purpose | Passed to |
| --- | --- | --- |
| `DB_USER`, `DB_PASS` | Database account, also used as `POSTGRES_USER` and `POSTGRES_PASSWORD` of the postgres container | postgres, ingest, bot, api, trace |
| `DEEPSEEK_API_KEY` | Key for the `deepseek` provider, which gathering, synthesis, follow rewriting, and ingestion analysis all select | ingest, bot, api |
| `JINA_API_KEY` | Embeddings, reranking, and Reader | ingest, bot, api |
| `VERTEX_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS` | Used with the `vertex` provider, which no role in `config/models.toml` selects; the latter is the host path of the service account JSON | bot, api |
| `HTTP_PROXY`, `HTTPS_PROXY` | Set when DeepSeek, Google, or Jina cannot be reached directly | ingest, bot, api |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_IDS` | Server. The latter is the comma-separated IDs of users allowed to run `/settings` and `/quota` | bot |
| `CORS_ORIGINS`, `API_BASE_URL`, `APPROVE_LINK_SECRET` | Server. Frontend CORS origins, the public API address in approval links, and the approval link signing key | api |
| `SMTP_USER`, `SMTP_PASS`, `ADMIN_EMAIL` | Server. Sending account and admin email; the mail server defaults to `smtp.gmail.com:587`, and its TLS certificate must pass verification. api sends access token and quota emails, and ingest sends alerts; when unset, these are only logged, and a token request returns a sending failure | ingest, api |
| `TRACE_DASHBOARD_TOKEN` | Server. Access token for Trace Console, also needed when running Trace Console locally | trace |

`DB_NAME` defaults to `DB`. Leave `DB_PORT` unset locally: `DB_HOST` and `DB_PORT` then default to `127.0.0.1` and `5555`, which connects through the SSH tunnel.

Unset port variables take their defaults from compose: `DB_PORT` is `5432`, `API_PORT` is `8000`, and `TRACE_DASHBOARD_PORT` is `8010`. `DB_PORT` is the host port that postgres is published on, bound to `127.0.0.1`.

Inside containers, `GOOGLE_APPLICATION_CREDENTIALS` is fixed at `/run/secrets/gcp-sa.json`. Compose mounts the service account JSON from the host there, read-only. When the host path is empty, the compose file fails to load, and every `docker compose` command fails.

To generate random values such as `APPROVE_LINK_SECRET` and `TRACE_DASHBOARD_TOKEN`:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### Tunable parameters

Tunable parameters are not in the template, and the defaults in code are the production values. To change one, add a line to `.env` locally, or to the service's `environment` in `docker-compose.yml` on the server. Models and prompts are not set by environment variables; see below.

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_MAX_STEPS`, `AGENT_HISTORY_TURNS` | `5`, `4` | Maximum steps of the gather loop, 1 to 6, with an error outside that range; history turns brought into the context. |
| `INGEST_<FIELD_NAME>` | See the next table | Any field of `IngestConfig`, such as `INGEST_FETCH_WORKERS`. |
| `VERTEX_LOCATION` | `global` | Vertex region. |
| `DEEPSEEK_BASE_URL`, `DEEPSEEK_TIMEOUT_SEC` | `https://api.deepseek.com`, `120` | Address and timeout in seconds of the OpenAI-compatible API. |
| `GEMINI_API_KEY` | None | Required with the `gemini_api` provider. |
| `NEWS_RERANK_MODE` | Unset, reranking on | `none` turns reranking off; any other value acts as unset. |
| `LANGSMITH_TRACING`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `LANGSMITH_ENDPOINT` | Off | LangSmith external observability, read by the `langsmith` library. |
| `BOT_SESSION_MAX_CHATS`, `BOT_SESSION_TTL_SEC`, `BOT_RATE_TRACK_MAX_CHATS`, `BOT_RATE_WINDOW_SEC`, `BOT_RATE_LIMIT`, `BOT_AUTO_DELETE_SEC`, `BOT_SEND_RETRY_ATTEMPTS`, `BOT_SEND_RETRY_BASE_SEC` | See `app/bot.py` | Session cache, rate limiting, message auto-deletion, and send retries of the Telegram bot. |
| `API_RATE_LIMIT`, `API_RATE_TRACK_MAX_IPS`, `APPROVE_LINK_TTL_SEC`, `SMTP_HOST`, `SMTP_PORT` | See `app/rate_limit.py`, `app/security.py`, `common/mail.py` | API rate limiting per access token, approval link lifetime, and mail server. |
| `MCP_RATE_LIMIT`, `MCP_DAILY_LIMIT`, `MCP_DAILY_LIMIT_TOTAL` | `30`, `300`, `2000` | Request limits of the MCP HTTP endpoint: per token per minute, per token per day, and across all tokens per day. |

The environment variable for an `IngestConfig` field is `INGEST_` plus the field name in uppercase, and the backoff table is written as comma-separated minutes:

| Field | Default | Meaning |
| --- | --- | --- |
| `discover_workers`, `fetch_workers`, `analyze_workers` | `8`, `3`, `4` | Threads per stage. |
| `fetch_limit`, `analyze_limit` | `60`, `60` | Maximum processed per round. |
| `embed_batch_size` | `32` | Articles per embed batch. |
| `discover_timeout`, `reader_timeout`, `embed_timeout` | `30`, `60`, `30` | Request timeouts in seconds; all discover requests use `discover_timeout`. |
| `fetch_max_attempts`, `analyze_max_attempts`, `embed_max_attempts` | `5`, `3`, `5` | Maximum attempts per stage. |
| `backoff_minutes` | `5,30,180,720` | Minutes to wait after a failure; beyond the length of the table, the last value applies. |
| `analyze_body_chars` | `30000` | Maximum body characters sent to analysis. |

### Models and prompts

Providers, model names, and temperatures are in `config/models.toml`, and prompts are in `config/prompts/*.toml`; neither has environment variables. After a change, a deployment builds it into the server's image, and local processes must be restarted: both directories ship with the image, and a process caches them after the first read.

| Role | Provider and model | Parameters | Purpose |
| --- | --- | --- | --- |
| `gather` | `deepseek`, `deepseek-flash` | Temperature 0.1 | Gather model; must support tool calling. |
| `final` | `deepseek`, `deepseek-flash` | Temperature 0.1 | Synthesis model. |
| `follow` | `deepseek`, `deepseek-flash` | Temperature 0 | Rewrites non-ASCII follows as English queries. |
| `analyze` | `deepseek`, `deepseek-flash` | Temperature 0, `max_tokens` 30,000, `json_mode` `true` | Ingestion analysis. |
| `embedding` | `jina-embeddings-v3` | None | Embeddings of articles and queries. |
| `rerank` | `jina-reranker-v3` | None | Search reranking. |

Rules for model settings:

- Providers come from `[providers.<name>]`: currently `gemini_api`, `vertex`, and `deepseek`. The first two call Gemini on Google AI Studio and on Vertex AI, and `deepseek` calls an OpenAI-compatible API.
- `DEEPSEEK_BASE_URL` can point to another compatible service, but all roles that select `deepseek` share one address and key.
- When the `model` of a role section is an empty string, the provider's `default_model` is used. A key that a role section does not accept is an error on read.
- When ingestion analysis switches to `vertex` or `gemini_api`, set `json_mode` in `[analyze]` to `false`. The effect of `response_format` on these two providers is unverified. Ingestion analysis is adapted only to OpenAI-compatible clients: failures are classified by openai exception types, and `max_tokens` is sent only to `ChatOpenAI`.
- The embedding model comes from `[embedding]`, and `ingest/embed.py` and `agent/retrieval/embeddings.py` read the same value.

## Local development

Python is 3.12, as in the image and CI, and the install command is the same:

```bash
pip install -r requirements.txt -c constraints.txt
```

`requirements.txt` declares version ranges for direct dependencies, and `constraints.txt` pins the exact versions of all dependencies. After changing the former, install into a fresh Python 3.12 virtual environment, pass the tests, and regenerate the latter with `pip freeze`.

By default, a local machine connects to the database on the server through an SSH tunnel, such as `ssh -N -L 5555:127.0.0.1:5432 <user>@<server>`, so local commands read and write the server's data. Commands that write to the database:

- `run`, `loop`, `requeue`, and `sync-sources` of `python -m ingest` write ingestion data.
- `python -m app.cli` writes traces.
- The `python -m eval` commands that connect to the database run only on the snapshot database named by `--db` and never write the production database; see [Evaluation snapshot databases](#evaluation-snapshot-databases).

Without a server, connect to a local postgres container. With `DB_PORT=5432` in `.env`, compose publishes the container on that port, and local commands connect to it; to create the tables, see [Schema](#schema).

The scripts in `scripts/db/` run through docker compose and act on the compose services of the machine they run on.

Entry points:

```bash
uvicorn app.api:app --host 0.0.0.0 --port 8000         # Web API, including the MCP HTTP endpoint /mcp
uvicorn app.trace_api:app --host 0.0.0.0 --port 8010   # Trace Console backend
python -m app.bot                                      # Telegram bot
python -m app.cli                                      # Command-line chat
python -m agent.mcp.stdio_server                       # MCP stdio server
python -m ingest run                                   # One ingestion round; see Ingestion operations
```

Only one ingestion process handles articles on a database, and `run` exits when one is already running. `run` and `loop` also call Reader, the models, and the embedding API.

Smoke scripts call real models; run them yourself and check the output:

```bash
python scripts/smoke/smoke_agent.py      # One call each to the gather and synthesis models, no database
```

Both frontends are Vue 3 + Vite projects on Node 24, matching the Trace image and the Pages build. After `npm install` in each directory, use `npm run dev` for development and `npm run build` to build:

| Directory | Dev server port | Proxy |
| --- | --- | --- |
| `web/chat/` | `5174` | `/api/*` is forwarded without the prefix to the Web API at `http://127.0.0.1:8000` |
| `web/trace/` | `5173` | `/trace-api/*` is forwarded to the Trace Console backend at `http://127.0.0.1:8010` |

The dev servers listen on the local address only; to open them from another device, use `npm run dev -- --host`.

In production, the `trace` container serves both the Trace Console build and the `/trace-api/*` endpoints; for publishing the web chat frontend, see [Automated deployment](#automated-deployment).

### Tests and CI

```bash
pytest tests -q
python scripts/encoding_guard.py --root . --report reports/encoding_guard/local.json
```

Tests do not read the developer's `.env`, and any database connection fails. `tests/conftest.py` replaces `common.script_env.load_env` with a no-op, and `psycopg2.connect` and the connection pool with functions that raise. Recorded samples for the ingestion parsing layer are in `tests/fixtures/ingest/`.

The CI workflow `.github/workflows/ci.yml` runs the encoding check and `pytest tests -v` on Python 3.12. Pull requests trigger it, and `deploy.yml` calls it on a push to `main`. The encoding check uploads a report, and its failure does not block the workflow.

### Code organization

- Application entry points are in `app/`.
- Agent orchestration, tools, and retrieval are in `agent/`; for the dependency boundaries between modules, see [Orchestration](ARCHITECTURE.md#orchestration).
- The ingestion pipeline is in `ingest/`. Parsing and decision logic are pure functions that access neither the network nor the database. HTTP requests go through `ingest/http.py`, model calls are in `ingest/analyze.py`, and SQL is collected in `ingest/store.py`.
- Modules shared by ingestion, the agent, and the entry points are in `common/`.
- `config/models.toml` and `config/prompts/*.toml` are read by `common/model_settings.py` and `common/prompt_text.py` respectively.
- Schema changes to `news` go in `sql/news.sql`, and those to the other tables in `sql/public.sql`.
- Deployment and database operation scripts go in `scripts/`, evaluation logic in `eval/`, and tests in `tests/unit/`.
- Run artifacts are not version-controlled: `reports/`, `eval/runs/`, caches, build output, and virtual environments.

## Deployment

The `docker compose` commands in this document all run at the repository root, and the Compose file is `docker-compose.yml` there. The project name is fixed by `name: deployment`, so the PostgreSQL volume `deployment_pg_data` does not change with the directory name.

| Service | Container | Port | Role |
| --- | --- | ---: | --- |
| `postgres` | `tech_news_db` | `5432` | PostgreSQL + pgvector. |
| `ingest` | `tech_news_ingest` | None | Ingestion pipeline, running `python -m ingest loop`. |
| `api` | `tech_news_api` | `8000` | Web API. |
| `trace` | `tech_news_trace` | `8010` | Trace Console. |
| `bot` | `tech_news_bot` | None | Telegram bot. |

The web chat frontend is not in Compose. Cloudflare Pages publishes it; see [Automated deployment](#automated-deployment).

All services have `restart: always`. To check status and logs:

```bash
docker compose ps
docker compose logs -f ingest
```

When the database connection pool is full, a request waits at most 5 seconds for a connection and then fails. Each Python process holds its own pool. The limits are 30 for `api` and `bot`, 5 for `trace`, and for `ingest` the largest of the discover, fetch, and analyze thread counts plus 1.

`api` runs as a single uvicorn process with no `--workers` in its command, because the stop endpoint looks up conversations in an in-process table of running turns. A turn takes one worker thread; `api` has 32, and turns beyond that queue.

### Automated deployment

After a push to `main`, `deploy.yml` runs the CI tests. When they pass, it connects to the server over SSH, pulls the commit that triggered it, builds the images, updates the schema, and restarts the services. When the tests or the build fail, the running services and the schema stay as they are. When the PostgreSQL image changes, it also rebuilds the indexes, and when a deployment fails before the rebuild, the next deployment does it. A push during a deployment queues a new deployment instead of interrupting the running one.

On a restart, `api` and `bot` get up to 120 seconds to finish the turns in progress. The services are then watched for 30 seconds, and the deployment is marked as failed when a container restarts or stops in that time. The steps on the server may take 20 minutes in total.

While `ingest` needs to stay stopped, do not push to `main` or restart the server. The `up -d` of a deployment restarts a manually stopped `ingest`, and `restart: always` starts it when the server reboots.

Cloudflare Pages builds the web chat frontend `web/chat/` from `main` and publishes it at `agent.trainingcqy.com`. The API address that the build requests is hardcoded in `web/chat/src/api.js`; change it to your own address when you deploy it yourself. Build settings of the Pages project: root directory `web/chat`, build command `npm run build`, output directory `dist`. The Node version comes from `web/chat/.node-version`.

### Schema

`bash scripts/db/apply_schema.sh` waits until the database accepts connections, runs `sql/public.sql` and then `sql/news.sql`, and can be run repeatedly. Automated deployment calls it.

The services keep answering requests during a schema update, so each statement waits at most 5 seconds for a lock and then stops the run, which can simply be repeated.

Dropping a column takes two pushes: the first removes its use from the code, and the statement that drops it is pushed after that deployment has finished. The schema is updated before the services restart, so with a single push the old code still running would fail.

### Evaluation snapshot databases

The evaluation runs on snapshot databases. To create one on the server:

```bash
bash scripts/db/snapshot_eval.sh <name>
```

The name must match `^eval_[a-z0-9_]+$` and be at most 63 characters long.

The script creates the database `<name>` in the same PostgreSQL instance and restores into it the `news` schema of the database configured in `.env`. `sql/public.sql` is also run on the new database, which gets `public.eval_snapshot` to mark it as an evaluation snapshot. The dump file is written to `${BACKUP_DIR:-~/backups}/<name>.dump`.

- The script does not stop `ingest`.
- The script exits when a database or dump file of the same name already exists.
- When a step after the dump fails, the script keeps the database and dump file it created and prints how to clean them up.

Evaluation commands never write the production database. The `python -m eval` commands name the snapshot database with `--db`. `run`, `retrieval`, `validate`, and `sheets` exit when connected to a database without the `public.eval_snapshot` table, which the production database does not have. `run` writes traces and follows to the snapshot database. For evaluation methods and commands, see [Evaluation](EVALUATION.md).

### Cloudflare Tunnel

Two domains point to host ports through the Tunnel, and the API and Trace services bind only to the host's local address:

| Domain | Origin |
| --- | --- |
| `agentapi.trainingcqy.com` | `http://localhost:8000` |
| `trace.trainingcqy.com` | `http://localhost:8010` |

### Trace Console

Open `trace.trainingcqy.com`, or `http://localhost:8010` locally, in a browser and enter `TRACE_DASHBOARD_TOKEN`. For what the dashboard shows, see [Observability](ARCHITECTURE.md#observability).

### MCP access

The MCP server is deployed with the api service at `https://agentapi.trainingcqy.com/mcp`. The transport is Streamable HTTP, and no extra Tunnel setup is needed. A client sends the web access token in a request header; the token is requested by email in the web app.

To add the server to Claude Code:

```bash
claude mcp add --transport http newsdb https://agentapi.trainingcqy.com/mcp --header "Authorization: Bearer <access token>"
```

Other clients are configured with the same address and header over Streamable HTTP. The server does not implement OAuth authorization, so only clients that can set a custom header can connect. For limits and responses, see [MCP server](ARCHITECTURE.md#mcp-server). The defaults of the limits are changed with the three environment variables under [Tunable parameters](#tunable-parameters); a variable reaches the container only after it is added to the `environment` of the api service in compose.

For local use over stdio, the client's launch command is `python -m agent.mcp.stdio_server`, with the repository root as the working directory. The process reads the repository's `.env` and connects to the database directly.

Tool calls made either way are written to traces and can be filtered by the MCP channel in Trace Console.

## Ingestion operations

The `ingest` container runs `python -m ingest loop` continuously and waits 300 seconds after each round. For stages and the state machine, see [Ingestion](ARCHITECTURE.md#ingestion). Commands:

| Command | Effect |
| --- | --- |
| `python -m ingest sync-sources` | Syncs `sources.toml` to the database |
| `python -m ingest run [--stage <name>] [--channel <key>]` | Runs one round without monitor; `--stage` is `discover`, `fetch`, `analyze`, `embed`, or `link`, and `--channel` limits only the channels that discover polls |
| `python -m ingest loop [--interval 300]` | Runs continuously, with monitor once at the end of the first round after 9:00 Beijing time each day |
| `python -m ingest status` | Each channel's last successful poll, the backlog in each state other than `ready`, and the failures of the last 24 hours, grouped |
| `python -m ingest requeue --status failed [--error-kind <kind>]` | Returns `failed` articles to the stage before the failure |
| `python -m ingest monitor [--dry-run]` | Computes contract metrics and sends alerts; `--dry-run` only logs |

On the server, run them inside the container, for example:

```bash
docker compose run --rm ingest python -m ingest status
docker compose run --rm ingest python -m ingest requeue --status failed --error-kind reader_http
```

While the long-running container is up, a manual `run` prints that an ingestion process is already running and exits with code 1. The reason is that `run` and `loop` share one PostgreSQL advisory lock; the other commands take no lock. When the channel given by `--channel` does not exist or is disabled, `run` exits with code 2.

Alert emails go to `ADMIN_EMAIL`: one when a channel fails 3 times in a row, and one when a `monitor` metric is out of bounds, listing the metrics out of bounds and all metrics of the day. When SMTP is not configured or the recipient is empty, alerts are only logged.

### Source maintenance

Publishers and channels are defined in `ingest/sources.toml`, the single source of truth. The file ships with the image, and a change enters the image through a deployment or `docker compose build ingest`. Then `docker compose run --rm ingest python -m ingest sync-sources` syncs it to the database.

- To add a channel, add a `[[channel]]` section; the publisher it references must already be registered in the file.
- To disable a channel, write `enabled = false` or delete its section. After a sync, the row's `enabled` is set to false, and the row and its existing sightings are kept.
- Each entry of `hosts` is a domain, or a domain plus a path prefix.
- Reading fails on duplicate entries, duplicate channel keys, a channel that references a nonexistent publisher, an `exclude_url` that is not a valid regular expression, or a `feed_timezone` that is not a valid time zone name.
- When a channel needs a different poll interval, change its `poll_minutes` in the database directly, 60 minutes by default. A sync writes only the definition columns and does not overwrite `poll_minutes` or the running-state columns.
- Channel-level parameters are in `config`:
  - `lookback_days`: entries whose publication time or sitemap `lastmod` is older than this many days are not stored; 3 by default.
  - `exclude_url`: entries whose URL matches this regular expression, case-insensitively, are not stored.
  - `max_path_segments`: entries whose URL path has more segments than this are not stored.
  - `url_pattern`: required for sitemap channels; only entries whose path contains this substring are taken.
  - `lastmod_optional`: sitemap entries without `lastmod` are kept.
  - `feed_timezone`: times in the feed are read as local time in this zone, ignoring the offset in the value; when that gives a time later than now, the offset in the value is used instead.
  - `body_from_feed`: a body of at least 1,500 characters carried by the feed is stored as the full text, without Reader.
  - `excerpt_only`: a paywalled source; only the feed summary is stored, and Reader is not called.
