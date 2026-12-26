# Architecture

TechNews Intelligence consists of an ingestion pipeline, storage, retrieval, an agent, entry points, and Trace observability. The ingestion pipeline `ingest/` writes to PostgreSQL continuously. The agent only reads news data: the gather model calls tools to find reports, and the synthesis model answers from the reports found. The facts in an answer come from reports in the database that were registered as evidence during the turn. The web app, the Telegram bot, and the command line call the agent through `agent.run_turn`. The MCP stdio server exposes three tools directly: `search_news`, `browse_news`, and `read_articles`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="architecture-dark.svg">
  <img src="architecture-light.svg" alt="Architecture">
</picture>

## Design trade-offs

Code does deterministic computation, and models do judgment and wording. Deduplication, story clustering, ranking, argument validation, routing, and citation checking are done in code. Summarization and classification, the choice of tools and arguments, and answer writing are done by models.

- **Stories as the unit of analysis**: Articles that report the same event are clustered into one story, and search results and importance ranking both count by story.
- **Publishers, channels, and sightings are stored separately**: Who published an article, which channel it was found through, and when it appeared there are three facts, each with its own table.
- **Processing state is stored in the article table**: Backlogs and failures can be queried directly with SQL. The cost is that several processes cannot work on the same stage concurrently.
- **Derived data can be rebuilt**: Story clustering can be recomputed from articles and embeddings. The derivation logic is written in unit-tested Python, not as database triggers.
- **Embeddings come from summaries, not from body text**: Some bodies are only excerpts and their lengths vary, while summaries have a uniform form, so story clustering uses one similarity threshold for all articles. The cost is that details of the body do not enter the embedding.
- **Vectors are ranked exactly within the time window, without an approximate index**: Every search has a time window. IVFFlat must be rebuilt periodically as data grows, and with default settings an approximate index returns fewer results than the limit under narrow filters. The cost is that latency grows with the time window; once the median latency at `days=365` exceeds 1 second, an approximate index will be used instead.
- **Paywalled outlets keep only the feed summary**: The channels of 5 paywalled outlets do not fetch the original pages, and their articles take part in story clustering and publisher counts as usual. The cost is that only the summary of these reports can serve as grounding.
- **Models map Chinese names to English ones, without an alias table**: The news database holds only English reports, and the model writes Chinese names in English, such as NVIDIA for 英伟达, so new names need no registration. The cost is that no alias table serves as a fallback when the model gets an English name wrong, and exact-match recall matches only the query itself.
- **LangGraph only orchestrates**: The graph handles parallel execution of the tool calls in a step, evidence registration in call order, and explicit routing. `create_agent` is not used: the two models see evidence differently and code checks the output after synthesis, and putting this into middleware would hide the control flow. No checkpointer is used: no feature needs to pause and resume across requests.
- **No task classifier**: The gather model chooses directly among 5 tools and `reply_to_user`, and the mapping from question types to tools is written in the gather prompt. Different questions differ in the tool arguments and in the evidence the synthesis model receives.
- **After a tool call, only `reply_to_user` can reply to the user directly**: The prompt forbids stating news facts in it, and any other text is returned to the model once instead of reaching the user. When the gather model asks both to hand over to synthesis and to reply directly, the turn goes to synthesis: at worst, synthesis yields a grounded answer or a fixed message, while a direct reply could send arbitrary text.
- **Code manages links**: Search results, read results, and the evidence block give only evidence IDs, code builds the source list from the IDs, and URLs in the synthesis output and in direct replies are removed. The gather model can read only links that appeared in the user's messages.
- **Code enforces limits, not prompts**: Steps, calls per step, total articles read, and repeated calls are all limited in code.
- **Memory decides only what to search and what to annotate, and models cannot write it**: Follows decide which subjects to search and from when, earlier answers mark the reports the user has already been told about, and what can be cited is always reports in the database. Models have no tool that writes memory: only users add and remove follows, and the channel layer updates the check time after a successful answer.
- **No open web research**: When a link the user gives is not in the database, `read_articles` returns that the link is not in the news database, and the gather model explains this through `reply_to_user`. For requests that are not about news, such as general knowledge, calculations, or writing code, the gather prompt requires explaining what the news database can answer instead of doing the task.
- **Found reports are not used for counting**: A search returns only the top-ranked stories, and the corpus comes from a small set of subscribed sources, not a census. When asked for report counts or shares, the gather model states that they cannot be counted, except for the numbers in the news database overview. The synthesis model may use story statistics to write that several outlets reported something, but not to prove that a fact holds or to infer coverage volume.

## Ingestion

The ingestion pipeline polls channels and processes new articles stage by stage until they are searchable. The agent does not depend on its running state: when `ingest` stops, stored articles remain searchable. The pipeline runs as a single-process loop, `python -m ingest loop`, and waits 300 seconds after each round. A channel is polled again only after `news.channel.poll_minutes` minutes have passed since its last poll, 60 by default.

### Sources

Channels have two roles, and all sources are in English.

| Role | Purpose | Channels |
| --- | --- | --- |
| Official | Releases from the companies and labs themselves, first-hand facts from the parties to an event | 12: 9 feeds, 3 sitemaps |
| Media | Independent coverage of the same events | 14 feeds, 5 of them paywalled outlets that keep only the feed summary |

Publishers and channels are defined in `ingest/sources.toml` and synced to the database with `python -m ingest sync-sources`. For channel-level parameters, see [Source maintenance](OPERATIONS.md#source-maintenance). Publishers fall into 8 groups by `kind`, such as `official` and `media`. An article's publisher is resolved from the domain and path prefix of its URL, and a publisher is created automatically for an unmatched domain.

Articles are deduplicated by canonical URL. `common/urls.py` does the canonicalization, for example lowercasing the host name and removing `www.` and tracking parameters. The event time `event_at` is the publication time, or the first-seen time when there is no publication time.

Topics and kinds are two closed vocabularies defined in `common/taxonomy.py`. There are 12 topics, 1 to 3 per article, and `general` can only be used alone. There are 9 kinds, 1 per article.

### Processing stages

From discovery to being searchable, an article passes through discover, fetch, analyze, embed, and link in order, with its state in `news.article.status`.

```
channel poll
  ▼
discover   filter by publication time and URL rules ─▶ canonicalize URL ─▶ resolve publisher ─▶ write article, state discovered ─▶ write sighting
  │        a URL seen again only updates its sighting
  │        when the feed carries the full text or the channel is paywalled, a new article goes straight to fetched without fetch
  ▼
fetch      call Jina Reader and extract the body, state fetched
  ▼
analyze    one model call outputs an English summary, topics, and kind, state analyzed; kind promo gives state excluded
  ▼
embed      call Jina to embed the summary as a 1024-dimensional vector, state embedded
  ▼
link       find the nearest neighbor within 3 days of the event time; join its story when similarity is at least 0.85
           and the story would span at most 7 days, otherwise start a new story
           write story_member, state ready; the article is now searchable
```

| Stage | Input state | State on success | Max attempts | When retries run out |
| --- | --- | --- | --- | --- |
| fetch | `discovered` | `fetched` | 5 | Still advances to `fetched`; `body_level` stays `excerpt` or `none` |
| analyze | `fetched` | `analyzed` | 3 | `failed` |
| embed | `analyzed` | `embedded` | 5 | `failed` |
| link | `embedded` | `ready` | Unlimited | link stops for the round, and the next round retries from the failed article |

- Each stage processes only articles whose `next_attempt_at` has passed. link processes them in ascending order of `event_at` and `article_id`, and the other stages in ascending order of first-seen time.
- On failure, `error_kind` records the failure type and a row is appended to `stage_failure`. Retries back off at 5 minutes, 30 minutes, 3 hours, and 12 hours. `python -m ingest requeue` returns `failed` articles to the stage before the failure.
- Articles whose body cannot be fetched are kept and still take part in story clustering and publisher counts; their summaries are generated from the title and excerpt alone.
- An `excluded` article keeps only its row, which stops the same URL from being stored again, and it is not searchable. Articles that analyze classifies as `promo`, and entries with neither a publication time nor `<lastmod>` on a channel's first poll, are recorded as `excluded`.
- **discover**: Candidates published before the channel's lookback period, 3 days by default, are dropped, and a publication time later than now counts as now. A poll of a sitemap channel fails when the response is not a `urlset`.
- **Body at discover**: Feed text is stripped of HTML tags and of the footers WordPress appends. On channels with `body_from_feed`, feed text of at least 1,500 characters is used as the full text. Channels with `excerpt_only` use the feed text as the excerpt and do not call Reader. For other new articles, feed text of at least 200 characters is stored as an excerpt until fetch.
- **fetch**: `ingest/extract.py` extracts the body from the full page Reader returns, excluding navigation, subscription boxes, footers, purchase link notices, and author bios after the body. On paywalled pages it extracts only the free part before the paywall notice and records the body level as `excerpt`. When an article has no publication time, it takes the one Reader gives. Ars Technica pages split the body among sibling elements, and Reader at times returns only the later ones when it reads the whole page, so articles on this site are read with the `X-Target-Selector` header, which limits the response to those elements; when that read gives no body, the same attempt reads the whole page once.
- **fetch failures**: A Reader response that is not 200 or not valid JSON, an origin status code of 400 or above, a warning that mentions captcha, or a body shorter than 200 characters counts as a failure. So does a response for another page whose title shares fewer than half its words with the feed title. When a Reader warning suggests a longer wait or enabling shadow DOM, or the failed result came from Reader's cache, the same attempt sends the request once more with the matching header and bypasses the cache.
- **analyze**: The input is the title, the publisher, and the first 30,000 characters of the body. The prompt requires an English summary of at most 90 words that states only facts the article gives. The output is validated with Pydantic and the vocabularies, and the summary must be 40 to 800 characters; on a validation failure, the same attempt resends once with the error message. The model and its parameters are under `[analyze]` in `config/models.toml`, and the prompt is in `config/prompts/analyze.toml`.
- **link**: Nearest neighbors are ranked exactly within the time window, and the neighbor's ID and similarity are recorded whether or not they reach the threshold.

### Running and monitoring

A round runs discover, fetch, analyze, embed, and link in order, and `loop` also runs monitor once a day to check contract metrics. When a stage raises an exception, it is logged and the next stage runs; unprocessed articles stay in their current state.

- A round holds a PostgreSQL advisory lock, so only one process handles articles at a time. When the lock cannot be acquired, a manual `run` exits with code 1, and `loop` skips the round.
- After 3 consecutive failures of a channel, an alert email goes to `ADMIN_EMAIL`.
- monitor runs in the first round after 9:00 Beijing time each day. It computes contract metrics over the articles first seen in the last 24 hours and emails `ADMIN_EMAIL` when a metric is out of bounds. When a sending account is configured and the email is not sent, the day's run does not count as done, and monitor runs again in the next round.
- The metrics are the number of searchable articles with empty topics or kind, the share of overlong summaries, the number of searchable articles, the analyze failure rate, and the body downgrade rate. The last four are compared with the daily median of the previous 14 days and are not judged while the baseline covers fewer than 7 days. The number of searchable articles is compared only with days of the same kind: Sunday and Monday in Beijing time, which cover the American weekend, are one kind, and the other days are the other.
- The body downgrade rate is the share without a full body among the articles Reader was asked for, including those still being retried; articles Reader is never called for are not counted.
- monitor also lists channels with at least 3 consecutive failures and channels with discovery lag. Discovery lag detects channels whose feed time zone is wrong and is checked for feed channels only: it is out of bounds when, over the last 7 days, the median time from publication to discovery exceeds the poll interval plus 2 hours, across at least 3 articles.

### Stories and importance

Every searchable article belongs to a story, and an article with no other report of its event forms a one-member story. A story's importance signals are aggregated from its member articles: the report count, the publisher count, whether it includes an official release, and the first and latest times. Browsing by importance sorts by publisher count and then latest time, both descending.

## Storage

PostgreSQL holds ingested data, user data, and traces, with the `vector` and `pg_trgm` extensions enabled. The `news` schema is defined in `sql/news.sql`, and the other tables in `sql/public.sql`. `scripts/db/apply_schema.sh` runs both files and can be run repeatedly.

| Table | Contents |
| --- | --- |
| `news.publisher`, `news.publisher_host`, `news.channel` | Publishers, domain mappings, and channels with their running state |
| `news.article` | One row per canonical URL: title, times, summary, topics and kind, body level, state, and retry information; `event_at` and the full-text column `search_tsv` are generated columns |
| `news.article_body` | Body text, from the feed or Reader |
| `news.article_embedding` | Summary embeddings, 1024 dimensions |
| `news.sighting` | Sightings, unique per channel and article; one article can appear on several channels |
| `news.story_member` | The story an article belongs to, with its nearest neighbor and similarity |
| `news.channel_poll`, `news.stage_failure` | The result of each poll; stage failures, append-only |
| `access_tokens` | Access tokens and quotas for the web app |
| `user_follow` | Users' follows and their English queries |
| `conversation_threads`, `conversation_messages` | Conversation threads and messages |
| `agent_runs`, `agent_trace_spans`, `agent_model_io` | Traces |

`agent_model_io` stores complete model inputs and outputs and is read only through Trace Console and controlled scripts.

## Retrieval

Retrieval takes articles within a time window and returns stories. With a query, `agent/retrieval/hybrid.py` runs three recall paths in one SQL statement, then fuses and reranks the results:

- **Lexical**: Postgres full-text search on `search_tsv`, ranked by `ts_rank_cd`. The query is parsed by `websearch_to_tsquery` with both the english and simple configurations, and an article must contain every word. When the embedding request fails, an article matches if it contains any word and is ranked first by how many words it contains, so longer queries still return results.
- **Semantic**: pgvector cosine distance on `news.article_embedding`, with the query embedding generated by Jina. This path is skipped without a query embedding, which is the case when the embedding request fails and in follow checks.
- **Exact**: The whole query is matched literally against titles and summaries, which covers proper nouns such as company names, product names, and model numbers. A query of ASCII characters only must not have a letter or digit right before or after the match, and other queries match as substrings. Titles are also matched by pg_trgm trigram similarity, which covers titles written slightly differently.

When a name in the query is followed by a number, the lexical and exact paths both match it written with a hyphen and with a space, such as `GPT-6.3` and `GPT 6.3`.

The three paths are fused with weighted RRF. A path scores `weight / (60 + rank)`, with weights of 1.0 for lexical, 1.0 for semantic, and 0.7 for exact. Candidates recalled only by the semantic path with similarity below 0.20 are excluded. Each path takes at most 72 articles, and the top 72 after fusion go to Jina Reranker, which reranks them by title, summary, publisher, and URL; the top 45 are kept. When reranking fails, the fused order is kept. `NEWS_RERANK_MODE=none` turns reranking off and takes the top 45 in fused order. Query embedding and rerank requests share one keep-alive HTTP session and are retried at most 2 times when no response arrives or the gateway returns 502, 503, or 504, without waiting for the `Retry-After` of the response.

Every search has a time window and filters on `event_at`. `days` counts calendar days in the user's time zone, including today: the window runs from midnight `days - 1` days ago to now. With `start_date`, the window starts at midnight that day, and with `end_date`, it ends at the end of that day. The current time comes from `agent.config.now_utc()`, which `run_turn` can fix at a given moment. A search can also take only articles that became searchable after a given moment, or exclude given canonical URLs. An article becomes searchable when the link stage assigns it to a story, and `story_member.assigned_at` records that moment.

Results are returned by story:

- **With a query**: Recall and reranking first yield 45 articles, which are deduplicated by story, and each story is represented by its top-ranked article. `sort=relevance` takes the top `limit` stories by the rank of their representatives. `sort=importance` first lists stories that have at least 2 publishers and a member that names the query in its title or comes from an official publisher of the same name. These stories are sorted by publisher count and then latest time, both descending, and relevance fills the remaining slots.
- **Without a query**: The top `limit` stories are taken from articles within the time window and the `topic`, `kind`, and `publisher_kind` limits. `sort=importance` sorts by publisher count and then latest time, both descending, and `sort=time` sorts by latest time, descending. Publisher count and latest time are computed over all members of a story.
- Stories taken without a query, and the stories that `sort=importance` lists first, consider only the `news`, `release`, and `research` kinds, or only the given `kind`. When such a story is not among the relevance results, its representative is chosen from the members that meet every condition, preferring official releases, then full text, then earlier publication.
- Each story carries statistics: the report count, the publisher count, whether it includes an official release, the first and latest times, and up to 6 other reports from the story. The other reports are limited by the same time window, searchable time, and excluded URLs as the representative, and those outside these limits are given only as a count. The other reports are not limited by `topic`, `kind`, or `publisher_kind`, so official releases are listed together with media coverage. Beyond 6 reports, reports whose publisher kind differs from the representative's are preferred.
- The match score is the maximum of the semantic similarity, the exact score `s / (1 + s)`, and the lexical score `s / (1 + s)`. When the top result scores below 0.30 and no story is listed by importance, the text returned to the gather model ends with a note that the results may be off topic.

## Agent

The agent splits a turn into gathering and synthesis: the gather model calls tools to collect evidence, the synthesis model writes the answer from the evidence, and code checks the citations.

### Orchestration

The agent organizes a turn with LangGraph's `StateGraph`, in `agent/graph/`. The graph state is `TurnGraphState`. Runtime objects such as the evidence registry and the stop event are kept in `TurnRuntime` and passed to nodes through `config["configurable"]["runtime"]`.

```mermaid
flowchart TD
    start([START]) --> prepare["prepare: build context"]
    prepare --> gather["gather: collect evidence"]
    gather -->|some calls pass validation| run_tool["run_tool × N in parallel"]
    gather -->|all calls rejected| collect
    gather -->|no tool call, reply_to_user, or steps used up| route{"route"}
    run_tool --> collect["collect: register evidence"]
    collect --> gather
    collect -->|fixed reply for follows| route
    route -->|direct, not_found or error| finish([END])
    route -->|citable evidence| synthesize["synthesize"]
    synthesize --> finalize["finalize: check citations"]
    finalize --> finish
```

| Node | Parallel | Responsibility |
| --- | --- | --- |
| `prepare` | No | Builds the thread context, registers earlier sources, and assembles the gather messages |
| `gather` | No | Calls the gather model, handles DONE and `reply_to_user`, and runs `prepare_call` on the other calls |
| `run_tool` | Yes, one branch per call | Runs `run_call`; read-only, never writes the registry |
| `collect` | No | Runs `commit_call` in call order to register evidence, and records the progress entries shown above the answer |
| `route` | No | Chooses by code rules among a direct reply, not found, the fixed reply for follows, and synthesis |
| `synthesize` | No | Renders the evidence block and calls the synthesis model |
| `finalize` | No | Parses the status, checks and renumbers citations, and builds the source list |

The gather system prompt carries the current time, the news database overview, the number of omitted turns, and where the user manages follows; code states the language of the current question next to it, determined as for synthesis.

Execution rules:

- **Gather loop**: Each step handles at most 5 tool calls; calls beyond that are recorded as rejected and still get a `ToolMessage`. There are at most 5 steps, set by `AGENT_MAX_STEPS` within 1 to 6, and one request reads at most 10 articles in total. The last result of each step ends with the remaining steps and reads. When the steps are used up, `gather` does not call the model and goes straight to `route`.
- **Parallelism**: The calls in a step are dispatched by `Send` to `run_tool` branches that run in parallel. Within one call, `check_follows` searches the follows in parallel on a thread pool, at most 8 at once. Evidence is registered only in `collect`, in call order, so the numbering does not depend on the order in which branches finish. Progress lines are emitted only by the three serial nodes `prepare`, `gather`, and `synthesize`.
- **Ending gathering**: Writing only DONE, with no tool call, hands over to synthesis. Calling `reply_to_user` makes its text the answer, and the other calls in the step do not run. When both appear, or the text of `reply_to_user` is only DONE, the turn is handled as DONE. When the model writes text other than DONE after calling tools and makes no tool call, the text is returned to it with a note and uses up a step. This happens at most once per turn and never on the last step; if the model writes text again, the text is ignored.
- **Routing**: When `reply_to_user` is called or no tool is called, the answer is `direct`; links, emoji, and evidence IDs are removed from the text, and an empty text is replaced by a fixed greeting. When the model writes only DONE without calling tools, the turn goes to synthesis to rework an earlier answer if the thread context registered citable earlier evidence, and gets the greeting otherwise. After tool calls, the turn goes to synthesis if there is citable evidence, and the answer is `not_found` if there is none. When there is none and every search and read of the turn failed or was rejected, the answer is `error` with `error_code` `retrieval_failed`. When the turn has no citable evidence and `check_follows` finds that the user has no follows or that none has new reports, the text of `not_found` is the matching fixed reply. The fixed reply for no new reports names each follow and the range searched; the fixed reply for no follows says where to add them, the follow list in the sidebar on the web page and the `/follow` command in Telegram. When a step calls only `check_follows` and a fixed reply applies, `collect` goes straight to `route`, and the gather model does not answer.
- **Synthesis and finalization**: The synthesis model sees the grounding and citation rules, the thread context, the current time, the question, and the evidence block. Code determines the language of the question by whether it contains Chinese and states it, and the answer must use that language. The model outputs `STATUS: answered` or `STATUS: insufficient` on the first line and cites evidence in the body with IDs such as `[E3]`. `finalize` checks the citations as described in [Evidence and citations](#evidence-and-citations).
- **Stopping**: Stopping a turn in the web app sets the stop event, which `gather` and `synthesize` check before calling a model, and `run_turn` ends with `stopped`. A model call already in progress completes, and its result is discarded.

| `Answer.status` | Meaning | Sources | Counts toward quota |
| --- | --- | --- | --- |
| `answered` | An answer grounded in evidence | Yes | Yes |
| `insufficient` | Material was found but is not enough to answer, and the model says so | Optional | No |
| `direct` | `reply_to_user` was called, or no tool was called | No | No |
| `not_found` | Tools were called but nothing citable was found, or the fixed reply for follows | No | No |
| `blocked` | The model answered without any valid citation, and the answer was blocked | No | No |
| `error` | A model call failed, a model output was cut off, every search failed, the synthesis output was empty, or a runtime exception occurred | No | No |
| `stopped` | The user stopped the turn in the web app | No | No |

The gather model must support tool calling and does not write answers from reports. The two models, the generation of follow queries, and the analyze stage of ingestion each have a section in `config/models.toml`. All four default to DeepSeek's `deepseek-flash`. Prompts and tool descriptions are written in English in `config/prompts/`; see [Models and prompts](OPERATIONS.md#models-and-prompts).

Boundaries:

- LangGraph appears only in `agent/graph/`. Retrieval, tools, the evidence registry, and citation checking are plain modules that can be tested without the graph.
- Tool arguments are validated only by Pydantic, and arguments not defined in the schema are rejected as well. A call whose arguments are not valid JSON is rejected too. The error text goes back to the gather model, which can correct the call within the remaining steps. Repeated calls are detected on the validated arguments, so writing out a default value does not make a call new; a call that failed does not count and can be retried with the same arguments.
- The MCP entry point does not require a link to appear in a user message before reading it; it only checks that the link is in the database.
- A turn runs at the current moment in the user's time zone: the prompts of both models carry the current date, weekday, time, and time zone, and time windows and dates in results are computed in that zone. The web app passes the browser's IANA time zone and falls back to `Asia/Shanghai`, as Telegram does, when it is invalid or missing; the CLI uses the local UTC offset.

### Tools

The gather model uses tools to search and read reports, check memory, or reply directly. Tools are registered in `agent/tools/registry.py`, their argument models are in `agent/tools/types.py`, and their descriptions are in `config/prompts/tools.toml`.

| Tool | Purpose |
| --- | --- |
| `search_news` | Finds reports on a specific subject and returns stories, 8 by default |
| `browse_news` | Browses stories in a time window without a subject, 20 by default |
| `read_articles` | Reads bodies by evidence ID or by a link the user gave |
| `read_history` | Reads answers the user received earlier, including in other conversations |
| `check_follows` | Takes no arguments and searches each follow for new reports since the last check |
| `reply_to_user` | Performs no action; `text` is the answer, and the turn ends |

- `search_news` requires `query`, in English and at most 200 characters; `sort` is `relevance` or `importance`, `relevance` by default. `browse_news` has no `query`; its `sort` is `importance` or `time`, `importance` by default. Sorting is described in [Retrieval](#retrieval).
- Both take the time window as `days`, 1 to 365 and 14 by default, or as a past period through `start_date` and `end_date`. `topic`, `kind`, and `publisher_kind` narrow the scope, and `limit` is 1 to 20.
- In `read_articles`, `ids` takes evidence IDs from search results or earlier answers, and `urls` takes only links that appeared in user messages, at most 5 each; a link whose query parameters are not in the database is looked up again without them. Each article is read up to `max_chars` characters, 40,000 by default and at least 800; a report without a stored body returns its summary.
- `read_history` and `check_follows` are described in [Context and memory](#context-and-memory).

The gather prompt maps question types to tools:

- A specific subject uses `search_news`, called once per subject in the same step when there are several. For how an event unfolded, the time window is widened, and the synthesis model narrates in date order.
- Without a specific subject, `browse_news` is called once.
- When details beyond the summary are needed, accounts need comparing, or the user gave a link, `read_articles` reads the body.
- For follow-ups on an event an earlier answer covered, `read_history` is called first, and the search starts from the date it gives.
- For new developments across all follows, `check_follows` is called once, followed by DONE.
- When the user asks to add or remove a follow, `reply_to_user` says where to do it, without calling `check_follows`.

A tool call has three phases, and only the commit phase writes the registry:

| Phase | Function | Node | Work |
| --- | --- | --- | --- |
| Prepare | `prepare_call` | `gather` | Checks the tool name, arguments, repeated calls, and read quota, and returns an `ok=False` result when a check fails |
| Run | `run_call` | `run_tool`, in parallel | Queries the database, reranks, and fetches bodies; exceptions become `ok=False` results |
| Commit | `commit_call` | `collect` | Registers evidence, refunds the quota for bodies not read, and builds the text returned to the gather model |

When the quota covers only some targets, the targets cut off are returned as failed reads.

### Evidence and citations

`EvidenceRegistry` in `agent/evidence.py` registers the material that appears in a turn and decides what can be cited. There is one instance per `run_turn`, and the identifier that stays stable across turns is the URL.

- **IDs**: `E1`, `E2`, and so on are assigned in order of first registration. Identity is decided by `url_key`, and registering the same material again reuses its ID.
- **Levels only go up**: `listed` is only listed, `summary` has a summary, and `fulltext` has the body. Only `summary` and `fulltext` evidence can be cited. Reading the same report again never replaces the body with a shorter part.
- **Earlier evidence**: Evidence registered from the thread context is marked as earlier evidence; once a tool in the turn registers or reads it again, it becomes evidence of the turn.
- **Writes happen only in serial nodes**: Only `prepare` and `collect` register and upgrade evidence, and parallel branches only read.
- **Annotations**: After `read_history` or `check_follows` commits, the registry records the reports that earlier answers cited and the date of the latest citation. `check_follows` also records which follow found each representative article, which follows have no new reports, and which have more new reports than are listed. This information appears as annotation lines in later search results and in the evidence block.

`search_news`, `browse_news`, and `check_follows` register in result order. Representative articles are registered at `summary` with story statistics, and the other reports from the story at `listed`. `read_history` registers the reports cited by matching lines at `summary`. Once `read_articles` reads a body, it raises the evidence to `fulltext`, or to `summary` for a report without a stored body, which makes a listed report citable.

In the synthesis model's evidence block, evidence of the turn comes first and earlier evidence after it. Each entry has the title, the publisher and its role, the date, topics, kind, story statistics, annotation lines, the summary, and the body read. An entry notes when no body is stored, and states how many characters were read when only the first part was. When the evidence block exceeds 120,000 characters, it drops, in order, earlier evidence, reports of the turn whose body was not read, and bodies read in the turn. Each is dropped starting from the last registered report; a report whose body is dropped keeps its entry with a note. Follows without new reports, and follows with more new reports than are listed, are named at the top of the evidence block and do not count toward the character budget.

`agent/citations.py` checks the synthesis output. It keeps only `[E…]` IDs of citable evidence, rewrites them as `[1]`, `[2]`, and so on in order of first appearance, removes numeric citations and URLs the model wrote itself, and builds the source list from the IDs. An ID in full-width brackets or written as `[citation:E…]` is read as `[E…]`. An ID written without brackets is rewritten too, unless it is a name in the question, the evidence, or a follow, such as the trade show E3. The status line is removed from the body; a status line on the first line written in Chinese or in a malformed format is removed as well, and an unrecognized status is treated as missing. A first line that holds a citation ID is body text, not a status line. It also corrects a unit error in Chinese answers. 亿 is 100 million, and a number written as N 亿 is multiplied by ten when the reports cited on its line give N billion and no amount close to N 亿. A number that the question gives in 亿 is left alone.

| Condition | Result |
| --- | --- |
| Empty model output, or status `insufficient` with no text left after the checks | `error`, with `error_code` `empty_synthesis` |
| Status `insufficient` with text | `insufficient`, no citation required |
| Status `answered` or missing, with at least one valid citation | `answered` |
| Status `answered` or missing, without a valid citation | `blocked`, with `error_code` `no_valid_citation` |

Fixed messages and the fallback greeting are in Chinese or English depending on whether the question contains Chinese.

### Context and memory

Memory decides what a turn searches and annotates, and comes in three kinds:

| Kind | Contents | Storage |
| --- | --- | --- |
| Working memory | The last few turns in the thread, and the reports cited by the latest answer with sources | No separate table; `agent/context.py` builds it within the request |
| Episodic memory | Answers the user received earlier and the reports they cited | `conversation_messages` of the web app, read through `read_history` and `check_follows` |
| Semantic memory | Subjects the user follows over time | `user_follow` |

**Thread context**: The last `AGENT_HISTORY_TURNS` turns are taken, 4 by default, where a turn is a user message plus the model message right after it. The channel layer persists history messages, and model messages carry the answer status and the source list.

1. The sources of the latest answer with sources in these turns are registered at `summary` in the turn's registry. A follow-up can read them directly by ID, and the synthesis stage can cite them.
2. The sources section is removed from model messages, `[n]` in the history is replaced by `[E…]` from the turn's registry, marks of unregistered sources are removed, and the first 6,000 characters are kept.
3. URLs that appear in the current question and in earlier user messages are recorded in `user_url_keys`, which `read_articles` uses to check where a link came from.
4. When the database query fails, registration is skipped with a warning, and the messages are returned as usual.

When the history has more turns than are brought in, the gather system prompt states how many were omitted. References in a follow-up, such as "tell me more about the second one", are resolved by the gather model when it fills in tool arguments. The thread context is truncated only by turn count, with no summary of long conversations. When the user asks to translate, shorten, or tabulate an earlier answer, the gather model writes only DONE, and the synthesis model reworks the answer from earlier evidence.

**Earlier answers**: Only the web app provides conversation records to `run_turn`: the latest 400 messages across all web conversations of the access token. Each answer with sources forms one earlier answer together with the nearest question before it.

- With keywords, `read_history` returns the relevant lines from the latest answers that mention them, and the reports these lines cite. It states the latest date among the cited reports and suggests searching for later reports from 2 days before it; the prompt requires keywords to include both the Chinese and the English name. Without keywords, it lists the date, question, and opening of the latest answers.
- After earlier answers are read, search results and the evidence block annotate the reports those answers cited with the citation date. When the user asks for follow-ups, the synthesis prompt requires one sentence recapping what the user was told, then what the unannotated reports add, by date; when there is nothing new, the answer says so.
- Telegram and the CLI have no conversation records: `read_history` returns that there are none, and `check_follows` excludes no reports.

**Follows**: On the web, the user ID is `email:` plus the email of the access token, and on Telegram it is `tg:` plus the chat ID. The CLI and MCP have no user ID and do not enable follows. Each user has at most 20 active follows, each of 1 to 200 characters. Removing a follow only sets `active` to false, and adding the same query again, ignoring case, restores the row. Adding a follow generates its English query `search_query`: a follow of ASCII characters only is used as is, and any other is converted to ASCII by one model call; if the conversion fails, adding fails.

- **Reading**: Follows are not put into the gather prompt; `check_follows` reads them. When a question names a subject, `search_news` is used even if the user follows it. `check_follows` searches each follow once with its `search_query`, without semantic recall, sorted by importance, with at most 5 stories per follow and a note when there are more, and returns the results grouped by follow. A follow checked before takes reports of the last 30 days that became searchable after the last check, and a follow never checked takes the last 14 days. Both exclude reports that earlier answers cited. In the evidence block, each representative article carries an annotation line naming the follow that found it and the range searched; the synthesis prompt requires one section per follow.
- **Writing**: When the answer is `answered`, the channel layer calls `record_turn`, which sets `last_checked_at` of the follows to the moment the turn began, so that the next check returns a report that became searchable while the turn ran. This covers the follows that `check_follows` searched successfully in the turn, including those without results; a `search_news` search for a subject of the same name does not count. When no follow has new reports, the answer is a fixed reply with status `not_found`, and the check time does not change. When the web app edits the last question, the check times first go back to what they were before the replaced turn, so the new answer can still find the same reports.
- **Failures**: When reading follows or conversation records fails, the tool call returns a failure, and its text goes to the gather model. When `check_follows` fails to read conversation records, it excludes no reports the user was told about and logs a warning. A failed search for one follow is marked on that follow only. A failure to write the check time is only logged.

## Entry points

The web app, the Telegram bot, and the CLI call the agent through `agent.run_turn`. The channel layer handles authentication, quotas, persistence, and rendering, and does not parse answer text. The MCP entry point does not go through the agent and offers the three tools for searching, browsing, and reading directly to external clients.

| Entry point | Implementation | Notes |
| --- | --- | --- |
| Web/API | `app/api.py`, `app/chat_service.py`, `web/chat/` | Token checks, rate limiting, quotas, conversation threads, and follows |
| Trace Console | `app/trace_api.py`, `web/trace/` | Tracing dashboard accessed with an admin token |
| Telegram bot | `app/bot.py` | Keeps sessions in process memory by chat ID; `/follow`, `/unfollow`, and `/follows` manage follows |
| CLI | `app/cli.py` | Local command line that keeps the conversation history in process |
| MCP | `agent/mcp/`, `app/mcp_http.py` | Server built on the official MCP Python SDK that offers three tools and the resource `news://corpus` over stdio or Streamable HTTP |

- `/request-access` mails the access token to the address. An address keeps one token: a later request sends the same token again, also after its quota is used up. The request returns 503 when the mail was not sent. An address can ask at most 5 times in 24 hours, and all addresses together at most 10 times a minute and 200 times in 24 hours; a request over a limit gets 429. The counts are kept in process memory and are cleared when the process restarts.
- `/chat` returns synchronously. `/chat-stream` pushes `start`, progress lines as `progress`, and the final `final` over SSE, or `error` on failure. `/chat-stream/{request_id}/stop` stops the token's streaming request in progress.
- A question has at most 4,000 characters. A request body has at most 64 KB, and a larger one gets 413, at `/mcp` as well.
- `/threads` lists conversations, and `/history/{thread_id}` reads or deletes a conversation, keeping its traces on deletion; `/follows` manages follows. When the web app edits the last question, the request carries `replace_last` and replaces the last turn of the conversation; it also carries `replace_question`, the question as the page shows it, and gets 409 when the conversation ends with another question.

The web app reserves one unit of quota before a turn starts. Only `answered` is charged, and the other statuses refund it. When no quota is left while a streaming request of the token is still running, a new question gets 429 and no used-up quota email is sent, because the running turn may give its unit back. For streaming requests, the worker thread running the turn settles the quota, also when the page disconnects, and a page that disconnects before receiving `final` is treated as a stop. Turns with status `error` or `stopped` are not written to the conversation history. Follows are added and removed only through the web `/follows` endpoint, the follow list in the web sidebar, and the Telegram commands.

The Telegram bot answers at most 4 chats at once, and the questions of one chat in order. The session and the check times of the follows are written only after the answer was sent, so an answer that did not arrive does not make the next check miss its reports.

### MCP server

The server is defined on the SDK's low-level `Server`, and the stdio and HTTP transports share one definition and one call path.

- It offers three tools, `search_news`, `browse_news`, and `read_articles`, whose names and argument schemas come from the agent's tool registry. Their descriptions are written for an MCP client in `config/prompts/mcp.toml`: the descriptions of the search and browse tools state what reports the news database holds and the date collection began, and `read_articles` accepts only `urls`. `check_follows` and `read_history` depend on a signed-in user and are not offered; a call to them is rejected as an unknown tool. The resource `news://corpus` gives an overview of the news database.
- Each call creates a new registry, so evidence IDs are valid only within one call's return value. A return is text only: the text the gather model gets, followed by the link of each report in it, listed by evidence ID. `read_articles` reads by these links, and a read that passes `ids` is rejected with a hint to pass the links instead.
- The stdio entry point `python -m agent.mcp.stdio_server` is used on a machine that can reach the database.
- Streamable HTTP is served at `/mcp` of the Web API. It is stateless: each request is answered independently and no session is kept. Only POST is accepted, and other methods get 405.
- HTTP requests are made with a web access token in the header `Authorization: Bearer <token>`; a missing or invalid token gets 401. Every token in the table is accepted, and MCP calls do not use the chat quota. The OAuth authorization flow of the MCP specification is not implemented, so a client must be able to set a custom header.
- Limits count HTTP requests, including handshakes and tool listings: 30 per minute and 300 per day for each token, and 2000 per day across all tokens; a request over a limit gets 429. The counts are kept in process memory, restart each calendar day in `Asia/Shanghai`, and are cleared when the process restarts.
- Tool runs are blocking database and HTTP calls and run in worker threads. At most 8 calls run at once and the rest queue, which leaves database connections for chat requests.

## Observability

A trace records the execution of one `run_turn` or one MCP tool call in three PostgreSQL tables. The code is in `agent/trace.py` and `agent/trace_store.py`.

| Table | Contents |
| --- | --- |
| `agent_runs` | One row per request: question, channel, thread, status, error, latency, tokens, warnings, and the routing, citation check, answer, and evidence table |
| `agent_trace_spans` | One row per span: type, parent span, start and end times, input and output, attributes, warnings, errors, and tracebacks |
| `agent_model_io` | The complete input messages and raw output of each model call |

Spans follow the semantic units of a turn, with the request row at the root of the tree:

| Type | Meaning |
| --- | --- |
| `context` | Context preparation: time zone, turns brought in, and evidence registered from earlier sources |
| `step` | One gather step: a gather model call with the tool runs and evidence registration it triggers; records how each call was handled and why it was rejected, and the text the model wrote when it ended gathering or was returned |
| `llm` | One model call, named `gather` or `final`; records the model, finish reason, and tokens |
| `tool` | One tool run, named after the tool; records the arguments, the result, and the text returned to the gather model or the MCP client |
| `search` | The search for one follow within `check_follows`; records the query, time window, and stories found |
| `embedding`, `retrieval`, `rerank` | Embedding, recall, and reranking inside `search_news` and follow searches; recall and reranking record candidate article IDs and scores |

- Follow searches do no semantic recall and have no `embedding`.
- Routing and citation checking take no measurable time and are recorded in the output of the request row. For each evidence ID, the evidence table shows the step that registered and upgraded it and the date of any earlier answer that cited it. It also shows whether the evidence went into the evidence block, whether it had a body, and its citation number.
- A step spans three nodes: `gather`, `run_tool`, and `collect`. LangGraph runs nodes in copied contexts, so a span cannot pass between nodes through a ContextVar. `TurnRuntime` therefore holds the `step`, and the tool calls of the step all use it as their parent span.
- Tokens follow the OpenTelemetry GenAI semantic conventions with five values: input including cache hits, output including reasoning, and the counts of cache hits, reasoning, and total. The request level sums them by model.
- Degradations are recorded as warnings and summarized on the request row. Examples are reaching the step limit, rejected calls, returned text written after tool calls, rerank fallback, a missing query embedding, an evidence block over its character budget, and content removed by citation checking.
- A request row with status `running` is written when the request starts. At the end, one transaction completes the row and writes the spans and the model inputs and outputs. Write failures are only logged, and spans still open at the end are recorded as `aborted`.
- Each MCP tool call writes one request row, including calls that are rejected. The channel is `mcp`, the question field holds the tool name and arguments, and the status is `ok` or `error`. The error code records the reason for a rejection or the type of an exception, or `read_failed` when every read target fails. The output records the caller's transport and token ID and the evidence registered by the call. Under the row are one `tool` span and the spans inside retrieval; a call rejected before it runs has no span. Tool listings and resource reads are not recorded.
- The model call that generates the query when a follow is added is not traced.

Trace Console reads these three tables. The left pane is the request list, which can be filtered by status and channel and searched; evaluation requests are hidden by default. The middle pane is the span tree and timeline. The right pane shows the details of the selected row, including where each warning occurred and what it means, the evidence table, and the complete model inputs and outputs. The gather model call that ends gathering gets its own row in place of its step, labeled as the end of gathering or as a direct reply, and does not count as a step. Clicking a conversation lists its turns in order. MCP calls are listed together with chat requests and can be filtered by channel, and their details show the caller and the registered evidence. `eval/trace_query.py --node-stats --since YYYY-MM-DD` reports the median latency and tokens by span type and name, and the gain from parallel execution.

LangSmith is optional external observability, enabled by the `LANGSMITH_*` and `LANGCHAIN_*` environment variables and independent of the in-house tracing.

## Directory layout

Code is organized into directories by layer:

| Path | Contents |
| --- | --- |
| `ingest/` | Ingestion pipeline |
| `agent/` | Agent: orchestration, tools, retrieval, evidence and citations, memory, tracing, MCP |
| `app/` | Web API, Trace Console backend, Telegram bot, CLI |
| `common/` | Shared modules: database connections, model factory, configuration loading, URL canonicalization, vocabularies, email |
| `config/` | Model settings `models.toml` and prompts `prompts/` |
| `web/chat/` | Web chat frontend |
| `web/trace/` | Trace Console frontend |
| `eval/` | Evaluation and trace query scripts |
| `scripts/` | Database, smoke test, and encoding check scripts |
| `sql/` | Schema |
| `tests/` | Unit tests |
