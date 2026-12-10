<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/title-dark.svg">
    <img src="docs/title-light.svg" alt="TechNews Intelligence" width="450">
  </picture>
  <br>
</div>

<br>

TechNews Intelligence is a question answering system for technology news. It continuously collects English technology news, and when a user asks a question, an agent searches the reports in its database and answers from them. You can ask about a company's recent activity, how an event unfolded, the main news of a day or a field, or new developments on the subjects you follow. Answers cite their sources by number, and code verifies the citations.[Try it](https://agent.trainingcqy.com)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img src="docs/architecture-light.svg" alt="Architecture">
</picture>

## Design highlights

- **Ingestion**: A long-running process polls official company channels and English technology media, extracts article text, generates summaries and embeddings, and groups reports of the same event into stories.
- **Retrieval**: Full-text, pgvector, and exact-match recall run in PostgreSQL. The results are fused with RRF, reranked with Jina, and returned as stories.
- **Agent**: LangGraph orchestrates two models: the gather model calls tools to find reports, and the synthesis model answers from the reports found. An answer without a valid citation is never sent.
- **Memory**: Follows decide what to search, and earlier answers decide from which day to search and which reports have already been covered. Neither is used as evidence.
- **Entry points**: The web app, a Telegram bot, the command line, and an MCP server. The MCP server offers three tools for searching, browsing, and reading, used locally over stdio or remotely over Streamable HTTP with an access token.
- **Observability**: The execution of each turn and each MCP tool call is written to the database, with the complete model inputs and outputs for turns, and viewed in Trace Console.
- **Evaluation**: A behavior regression suite, a benchmark, and a retrieval evaluation run on snapshot databases, and the judge is calibrated; see [Evaluation](docs/EVALUATION.md).

## Quick start

Running the system requires API keys for DeepSeek and Jina.

Server deployment:

```bash
git clone https://github.com/Trainingcqy/TechNews_Intelligence.git
cd TechNews_Intelligence
cp .env.example .env                 # fill in every variable, including the commented-out server ones
docker compose up -d postgres
bash scripts/db/apply_schema.sh      # create the tables
docker compose up -d
docker compose run --rm ingest python -m ingest sync-sources   # sync sources; ingest then starts polling
```

The web chat frontend `web/chat/` is not part of Compose; to publish it, see [Automated deployment](docs/OPERATIONS.md#automated-deployment).

Local development requires Python 3.12:

```bash
pip install -r requirements.txt -c constraints.txt
pytest tests -q                      # no database connection
python -m app.cli
```

By default, `app.cli` connects to the database on the server through an SSH tunnel. It can also connect to a local postgres container; for the configuration, see [Development and Operations](docs/OPERATIONS.md).

## Documentation

- [Architecture](docs/ARCHITECTURE.md): the mechanisms and design trade-offs of each layer.
- [Development and Operations](docs/OPERATIONS.md): configuration, deployment, and ingestion operations.
- [Evaluation](docs/EVALUATION.md): methods, results, and commands.

## License

[AGPL-3.0](LICENSE)
