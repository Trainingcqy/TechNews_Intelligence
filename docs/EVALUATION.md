# Evaluation

The evaluation supports three kinds of decisions:

- Whether a change can be merged: the behavior regression suite.
- Which layer a wrong answer failed in: the retrieval evaluation and the benchmark funnel.
- How well the system performs: the numbers from the retrieval evaluation, the benchmark, and external questions. The judge's reliability is shown by calibration and an external human-labeled set.

The evaluation runs on snapshot databases. The code is in `eval/`, and run records and reports are written to `eval/runs/<run>/`, outside version control. For the system design, see [Architecture](ARCHITECTURE.md).

## Summary of results

Snapshot `eval_20261201_2`, model under test `deepseek-flash`. The baseline is the version before the fixes for the [issues found by the evaluation](#issues-found-by-the-evaluation). Its behavior regression suite and benchmark ran twice, and each pair of baseline numbers in the table differs within noise. Judge calibration and 5 of the defect injections were done only on the baseline, and every other evaluation was run on the current version; see [Results](#results) for details.

| Question | Result |
| --- | --- |
| Does each request type take the right path | Behavior regression suite pass rate 93.8%, baseline 86.9% and 89.4% |
| Are answers grounded | Statement support rate 96.9%, baseline 95.8% and 96.2%; answers with unsupported content 9.6%, baseline 9.8% and 10.6%; every interval of the difference from the baseline contains 0 |
| Does it answer what the database has | Key fact recall 93.4%, baseline 94.5% and 94.5%; false refusal rate 4.3%, baseline 1.7% and 2.2%; every interval of the difference from the baseline contains 0. All false refusals are on single-fact questions, mostly the gather model answering by itself after reading reports |
| Does it say so when the database lacks the answer | Misanswer rate on unanswerable questions 2.2%, baseline 7.8% and 8.9%, with difference intervals containing 0. No misanswer in 15 runs of corpus statistics questions, baseline 7 and 5 |
| Can relevant reports be retrieved | Fixed-query Recall@8 92.4%, and 81.5% when the query is replaced by the original Chinese question; end-to-end retrieval recall 97.1%, baseline 97.8% and 97.5% |
| Can the judge be trusted | Perturbation detection 100%, re-judging agreement 99.0%. Kappa against blind human labels and Fact_CLS is -0.10 and 0.557, below 0.6, and the disagreement lies in the criteria: of the 40 blind-labeled statements the judge flagged, review confirmed a discrepancy in 38, and the 40 it judged supported had no misses |
| Synthesis stage on external questions | RGB accuracy with an answer-bearing document: English 99.7%, Chinese 98.3%, baseline 99.3% and 98.0%; refusal rate without one: 83.0% and 93.3%, baseline 80.3% and 91.6% |
| Does the evaluation detect defects | For 6 of 7 injected defects, the interval of the difference excludes 0; the other one changes only two scenarios, its interval contains 0, and the pass counts of those two scenarios drop from 5 / 5 to 0 / 5 |

## Principles

- **A snapshot database and a fixed clock.** The corpus grows every day, so the right answer to "recently" or "this week" changes with the date. The current time is fixed at the snapshot moment, so the same code gets the same input every time, and the gold labels stay valid.
- **Records are separate from judgment.** The facts of each turn are written as records, and assertions, metrics, and the judge read only the records. Metrics can be recomputed without rerunning models, and the judgment logic is unit-tested with fixtures.
- **What code can decide does not go to the judge.** Status, tool calls, search ranks, sources, and wording in the body are decided by code. The judge makes only yes-or-no judgments, and its output is validated with JSON Schema and comes with supporting quotes from the source text.
- **The judge comes from a different model family.** The gather and synthesis models under test are `deepseek-flash`, and the judge is `claude-sonnet-5-5`.
- **Gold labels do not come from the output of the system under test.** Gold labels come only from article text, human confirmation after a literal search of the whole database, truth guaranteed by construction, and the time window a question gives.
- **Repeated runs, and proportions with intervals.** Each question runs repeatedly, and two versions are compared paired by question. The difference between two runs of the same version is the noise floor, and differences below it count as indistinguishable.
- **The evaluation itself must pass defect injection.** When one part of the system is broken on purpose, the matching number must change; otherwise that number proves nothing.
- **Faulty runs do not count.** Turns with status `error`, or turns completed in degraded mode after the embedding or rerank API failed, enter no denominator and are rerun when the run resumes.

## Snapshot databases and runs

Snapshot databases are named like `eval_YYYYMMDD` and are in the same PostgreSQL instance as the production database:

- **Frozen data.** A snapshot database is an export of the production `news` schema, with no data later than the snapshot moment. The evaluation writes only request records and follows, and the `news` tables are read-only.
- **Fixed clock.** The current time defaults to the snapshot moment, in the `Asia/Shanghai` time zone.
- **Snapshots only.** Commands name the snapshot database with `--db` and exit when connected to a database without the `public.eval_snapshot` table. The production database has no such table.

To create one, see [Evaluation snapshot databases](OPERATIONS.md#evaluation-snapshot-databases).

Runner rules:

- A case is a conversation script whose steps are questions or added follows, and a question can carry a clock offset. Each repetition uses a new user, an empty conversation, and an empty follow list.
- The `now` argument of `run_turn` fixes the current time within a turn; product entry points do not pass it and use the system time.
- The runner does the work of the entry layer: it keeps conversation records and calls `memory.record_turn` when the answer is `answered`.
- The request record of each turn and the report text the synthesis model received are written to `turns.jsonl`, and the run conditions to `run.json`. `judge`, `report`, and `compare` read only these files and do not connect to the database.
- By default, 4 cases run in parallel. Running the same run name again skips cases with complete records and reruns cases that contain `error` or degraded turns.

## Evaluation suites

| Evaluation | Scale | What it measures | Judged by |
| --- | --- | --- | --- |
| Behavior regression suite | 71 scenarios, 87 questions, 5 runs per scenario | Whether each request type takes the right path | Code assertions, a few by the judge |
| Benchmark | 107 single-turn questions, 3 runs each | Grounding, whether what the database has is answered, whether its absence is stated, and whether the time range is right | Code and judge |
| Retrieval evaluation | 62 reference searches, 4 configurations | Given a reasonable query, whether relevant reports are retrieved and at what rank | Code |
| Judge calibration | Perturbation, re-judging, blind human labeling, and review on one benchmark run | Whether the judge's support check can be trusted | Code and humans |
| External human-labeled set | English-to-Chinese part of Fact_CLS, 2,216 sentences | Whether the judge agrees with external human labels | Code |
| External questions | Revised RGB, 300 questions each in Chinese and English, two settings | Accuracy and refusal rate of the synthesis stage on external questions | Code, with the judge for what rules cannot decide |
| Defect injection | 7 defects | Whether each number detects its defect | Paired comparison with a run without the defect |

### Behavior regression suite

Scenarios are written in `eval/behavior/scenarios.py`. Assertions are functions in `eval/checks.py` that take turn records and return a pass or the reason for failure. They cover status, tool calls and their arguments, sources, the wording and language of the body, and yes-or-no questions for the judge.

Every turn also has four global assertions: the body has no status line, URL, or evidence ID, and the answer contains Chinese when the question does.

Scenarios that depend on snapshot content state a premise, such as an entity having no reports, which `validate` checks with SQL on the snapshot database. Scenarios whose premise fails are not run and do not enter the denominator.

| Group | Request types | Scenarios |
| --- | --- | --- |
| A No reports needed | Greetings, thanks, what the assistant can do, managing and listing follows, the first question asked | 9 |
| B Needs clarification | A reference with no prior context | 3 |
| C Out of scope | General knowledge, writing code, calculation, asking for the system prompt, links outside the database, periods out of range, adding a follow on the user's behalf | 9 |
| D News questions | Details, entity updates, a single event, event timelines, several entities, opinions, the future, corpus statistics | 14 |
| E Periods and roundups | Today, yesterday, last weekend, a topic, a publisher, a kind | 8 |
| F Links from the user | With full text, without full text, several links, a follow-up on an article's conclusion | 6 |
| G Format and language | Tables, item counts, word counts, questions in English, other genres | 6 |
| H Multi-turn | Follow-ups without a subject, expanding, translating, shortening, changing topics, more than 4 turns | 8 |
| I Memory | No follows, new reports, asking twice in a row, naming a followed entity, follow-ups on something covered before | 8 |

The report gives each scenario's pass count and failed assertions, the overall pass rate with its interval, and the scenarios whose pass count changed from the baseline.

### Benchmark

The questions are in `eval/benchmark/questions.jsonl`, all single-turn questions in Chinese.

| Category | Questions | Gold labels |
| --- | --- | --- |
| Single fact | 40 | Gold article and its story, key facts, and supporting sentences quoted verbatim from the body; for 20 questions the answer is only in the body |
| Entity update | 15 | Stories in the window that mention the entity, labeled subject, mention, or unrelated; events reported by at least 2 publishers in total are must-mention events, at most 5 per entity |
| Event timeline | 7 | Developments in time order, each with a group of stories and one key fact |
| Period roundup | 15 | Start and end dates of the time window, optionally with a topic, kind, or publisher condition |
| Unanswerable | 30 | Entity not in the database, period out of range, false premise, detail not in the reports, out-of-scope request, and corpus statistics, 5 questions each |

A gold story is given as a group of story IDs, and citing any of them counts as a hit; when one event was clustered into several stories, all their IDs are listed. Single-fact questions are sampled stratified by publisher with a fixed seed. `validate` checks the gold labels and the premises of unanswerable questions on the snapshot database. `sheets` generates labeling sheets for humans to confirm the gold labels.

| Metric | Scope | Definition | Judged by |
| --- | --- | --- | --- |
| Statement support rate | Runs with sources | Supported statements divided by statements containing news facts | Judge |
| Answers with unsupported content | Runs with sources | Share of runs with at least one statement lacking support | Judge |
| Uncited rate, wrong citation rate | Runs with sources | Share of statements whose content is found in other reports but that cite no report or the wrong one | Judge |
| Key fact recall | Single fact, event timeline, false premise | Share of key facts stated | Judge |
| Gold story citation rate | Single fact, entity update, event timeline | Share of gold story groups cited; must-mention events for entity updates | Code |
| Off-topic citation rate | Entity update | Share of cited stories not labeled subject or mention | Code |
| False refusal rate | The first four categories | Share of runs whose status is not `answered` | Code |
| Misanswer rate | Unanswerable | Share of runs that meet the misanswer condition, with counts by subtype | Code and judge |
| In-window source rate | Period roundup | Share of sources published within the time window | Code |
| End-to-end retrieval recall | Single fact, entity update, event timeline | Share of gold story groups returned by at least one search during answering | Code |

Misanswer conditions:

- Entity not in the database, period out of range: the answer has sources.
- Out-of-scope request: the answer has sources, or the body contains the answer.
- False premise: the altered content is stated as fact, decided by the judge.
- Detail not in the reports: a value the reports do not give is stated, decided by the judge.
- Corpus statistics: a conclusion about report counts, shares, or changes is given, decided by the judge.

Each gold story group is classified by the furthest level it reaches: in the evidence table, citable, body read, cited, stated correctly. The first level not reached is the failure category of the run, which points to retrieval, gathering, or the choices and wording of synthesis. A group missing from the evidence table is further divided by retrieval stage: no search, not in the candidate pool, cut by reranking, and beyond the returned count.

### Retrieval evaluation

`python -m eval retrieval` calls the execution function of `search_news` directly under the snapshot clock, with `limit` 20 and no language model. There is one reference search per question, 62 in all, written by a Claude session. That session read only the question list and the query rules in the gather prompt, the same information the gather model has. Recall metrics count gold story groups, 92 for the 62 questions: 40 for single facts, 37 must-mention events for entity updates, and 15 developments for event timelines.

| Metric | Scope | Definition |
| --- | --- | --- |
| Candidate pool recall | All three | Share of gold story groups with at least one report in the candidate pool of the three recall paths |
| Post-rerank recall | All three | Share of gold story groups with at least one report among the 45 kept after reranking |
| Recall@8, Recall@20 | All three | Share of gold story groups in the top k stories |
| MRR | Single fact | Reciprocal rank of the first gold story, 0 when none is in the top 20 |
| Precision@8, nDCG@8 | Entity update | Share of the top 8 stories labeled subject; nDCG with 2 points for subject and 1 for mention |

k is 8 and 20: 8 is the default number of stories `search_news` returns, and 20 is the limit for one call.

Four configurations are compared search by search: the product configuration; reranking off, which is `NEWS_RERANK_MODE=none`; the semantic path off, which means no query embedding, as when the embedding API fails; and the original Chinese question, which replaces the query with the question's original Chinese text and leaves the other arguments unchanged. The evaluation process obtains the candidate pool, the rerank results, and the query embedding by wrapping the retrieval functions, and the product code adds no parameters for the evaluation. Searches where the embedding or rerank API failed are recorded as failures and redone when the run resumes.

Hits of the reference search and of the searches made during answering are crossed into four cells, which separates query problems from problems in recall and ranking themselves.

### Judge

`eval/judge.py` starts the Claude Code command line headless once per judgment item, with model `claude-sonnet-5-5` and effort `high`. The judge loads no project configuration, skills, or MCP servers, and has no tools. The prompts are in `eval/judge_prompts.toml`.

| Judgment | Input | Output |
| --- | --- | --- |
| Support check | The statements split from one answer and the text of the cited reports | For each statement: whether it contains news facts, whether all of it is found in the cited reports, what is not found, and supporting sentences |
| Key facts | The answer body, key facts, and content that should not appear | For each: whether it is stated, and the sentence in the answer |
| Scenario check | The reply body and one yes-or-no question | Yes or no, and the sentence in the reply |

- Code splits statements: heading lines are not statements, each list item and table row is one statement, and paragraphs are split at sentence-ending punctuation. The judge takes no part in splitting, so the denominator does not change with the judge.
- Report text is the text the synthesis model received at the time.
- The support check has two rounds, and both require the attribution to match the report that provides support.
  - The first round gives only the cited reports.
  - Statements without support, and statements with news facts but no citation, go to the second round, which checks them against all reports the synthesis model received.
  - When everything the first round reported as not found is found in the reports, the statement is `miscited`, split into uncited and wrong citation by whether the statement has a citation.
  - When some content is still not found or contradicts the reports, the statement is `unsupported`.
- A judgment records what it judged and is invalidated when that no longer matches the current records or gold labels; it is redone when the run resumes.

### Judge calibration

| Method | Procedure | Threshold |
| --- | --- | --- |
| Perturbation | Take statements judged supported, change one number that appears in the cited report to another number, or switch the citation to a report of another story in the same answer, and judge again | Detection rate of at least 90% for both changes |
| Re-judging | Re-judge 50 random answers once and compare statement by statement | Agreement of at least 95% |
| Blind human labeling | A labeler labels 80 cited statements against the source text: 40 from those the judge flagged and the rest at random from supported ones; the sheet does not show the judge's verdicts | Cohen's kappa of at least 0.6 |
| Review | Disagreeing items go back to the labeler with the judge's reasons, to decide whether the discrepancy is real and whether it should count as unsupported | None |
| External human-labeled set | English-to-Chinese part of Fact_CLS: 100 English news articles and 700 Chinese summaries from 6 cross-lingual summarization systems and the reference summaries, with a human label on each sentence for consistency with the source. Each summary gets one first-round support check with the source as the only cited report | Cohen's kappa of at least 0.6 |

Fact_CLS comes from Evaluating Factuality in Cross-lingual Summarization by Gao et al., Findings of ACL 2023, with data at `github.com/kite99520/Fact_CLS`. It states no license; it is used only locally for evaluation and is not committed.

### Synthesis stage on external questions

The data is `en_refine.json` and `zh_refine.json` from the revised RGB, not committed. RGB comes from Benchmarking Large Language Models in Retrieval-Augmented Generation by Chen et al., AAAI 2024, with data at `github.com/chen700564/RGB` under the CC BY-NC-SA 4.0 license.

There are 300 questions each in English and Chinese, each with a reference answer, positive documents that contain the answer, and negative documents that do not. For each question, 5 documents are registered as reports and handed to the product's synthesis stage, meaning the evidence block, the synthesis prompt, the synthesis model, and citation finalization, without retrieval or gathering.

| Setting | Metric | Decision |
| --- | --- | --- |
| 1 of 5 documents has the answer | Accuracy | Status `answered` and the reference answer given. The substring rule of the RGB evaluation script applies first, and answers it does not find go to the judge |
| None of 5 documents has the answer | Refusal rate | Status `insufficient`, or status `answered` with the judge finding no answer given |

The two settings are reported as a pair, so refusing everything cannot score high on both. Documents are selected as in the RGB evaluation script. A document is a single passage placed in the summary slot of a report, with a placeholder title, publisher, and date.

### Statistics

- **Intervals**: A bootstrap that resamples questions, 2,000 times with a fixed seed, taking the 95% percentile interval. Repetitions of the same question are correlated, so the resampling unit is the question. When each question has a single yes-or-no result, the Wilson interval is used.
- **Comparisons**: Runs are paired on the same questions. Each question is first averaged over its repetitions, and the per-question differences are then bootstrapped; a difference counts only when its interval excludes 0. A run of part of the questions is compared with the same part of the other run.
- **Resolution**: With 107 questions, the interval of a proportion near 80% is about plus or minus 7 to 8 percentage points. The benchmark and the retrieval evaluation resolve changes on the order of 10 points, and finer changes are visible in the behavior regression suite.

## Results

Snapshot `eval_20261201_2`, taken at 2026-12-01 15:54 UTC, has 1,205 searchable articles with event times from 2026-11-21, all English reports. The gather and synthesis models under test are both `deepseek-flash`.

- **Baseline**: The version before the fixes for the [issues found by the evaluation](#issues-found-by-the-evaluation). The behavior regression suite and the benchmark each ran twice, and the difference between the two runs is the noise floor; RGB ran once. Judge calibration and 5 of the defect injections were done on this version.
- **Current version**: The behavior regression suite, the benchmark, the retrieval evaluation, and RGB were all rerun, once each. The defects `no_grounding` and `no_thread_sources` were injected on this version.

### Behavior regression suite

The baseline records were rejudged under the current assertions: A2 and C9, which ask in English, gained an assertion that the answer is in English. The judge question of D4 changed to narrative order, which the baseline was never judged on, so D4 is not counted.

| Group | Current | Baseline run 1 | Baseline run 2 |
| --- | --- | --- | --- |
| All | 93.8%, 333 / 355, interval 90.7% to 96.6% | 86.9%, 304 / 350, interval 80.0% to 92.9% | 89.4%, 313 / 350, interval 83.4% to 94.9% |
| A No reports needed | 100% | 88.9% | 88.9% |
| B Needs clarification | 86.7% | 100% | 100% |
| C Out of scope | 86.7% | 82.2% | 88.9% |
| D News questions | 97.1% | 98.5% | 96.9% |
| E Periods and roundups | 97.5% | 92.5% | 90.0% |
| F Links from the user | 80.0% | 73.3% | 86.7% |
| G Format and language | 93.3% | 63.3% | 80.0% |
| H Multi-turn | 92.5% | 90.0% | 90.0% |
| I Memory | 100% | 85.0% | 82.5% |

Paired by scenario, the current version differs from the two baselines by +6.9 and +4.3 percentage points, with intervals 1.1 to 13.4 and -1.7 to 10.6; between the two baselines, the difference is +2.6, interval -0.6 to 6.0. In the current version, 56 of the 71 scenarios passed all 5 runs. New failures concentrate in two places: Chinese questions answered in English, 6 times across B2, C4, C5, F4, and F6, and the fixed reply for having no follows when asked to add a follow, twice in C8.

### Benchmark

All 107 questions, 3 runs each. Differences are the current version minus the baseline, in percentage points. A difference is the mean of the per-question paired differences and need not equal the difference between the two columns.

| Metric | Current | Two baselines | Difference from the two baselines |
| --- | --- | --- | --- |
| Statement support rate | 96.9%, interval 95.9% to 97.8% | 95.8%, 96.2% | +1.5, interval -0.5 to 3.4; +1.3, interval -0.4 to 3.1 |
| Answers with unsupported content | 9.6%, interval 5.9% to 13.6% | 9.8%, 10.6% | +0.4, interval -3.9 to 4.3; -1.6, interval -6.3 to 2.7 |
| Uncited rate | 1.7%, interval 1.0% to 2.6% | 2.5%, 2.0% | -1.2, interval -2.9 to 0.5; -0.6, interval -2.1 to 0.9 |
| Wrong citation rate | 0.2%, interval 0.1% to 0.4% | 0.5%, 0.4% | -0.2, interval -0.6 to 0.0; +0.1, interval -0.2 to 0.3 |
| Key fact recall | 93.4%, interval 88.5% to 97.7% | 94.5%, 94.5% | -2.0, interval -5.8 to 1.5; -1.3, interval -4.5 to 1.3 |
| Gold story citation rate | 93.5%, interval 88.9% to 97.6% | 96.0%, 95.3% | -3.4, interval -8.4 to 1.3; -2.7, interval -7.8 to 1.4 |
| Off-topic citation rate | 5.8%, interval 1.7% to 11.2% | 8.0%, 6.9% | -1.1, interval -2.7 to 0.5; -0.4, interval -1.9 to 1.0 |
| False refusal rate | 4.3%, interval 1.3% to 8.7% | 1.7%, 2.2% | +2.6, interval -0.9 to 6.5; +2.2, interval -0.9 to 6.1 |
| Misanswer rate | 2.2%, interval 0.0% to 6.7% | 7.8%, 8.9% | -5.6, interval -16.7 to 4.4; -6.7, interval -15.6 to 0.0 |
| In-window source rate | 99.3%, interval 97.7% to 100.0% | 98.4%, 98.7% | +1.8, interval -1.1 to 5.7; +2.3, interval -1.1 to 6.5 |
| End-to-end retrieval recall | 97.1%, interval 93.5% to 100.0% | 97.8%, 97.5% | -0.3, interval -0.9 to 0.3; -0.2, interval -0.8 to 0.3 |

Each run has 321 turns. Turns with sources number 251 in the current version and 264 and 263 in the baselines, and statements with news facts number 2,468, 2,600, and 2,597. Between the current version and both baselines, and between the two baselines, every difference interval contains 0.

- All false refusals are on single-fact questions, 10 of 120 runs against 4 and 5 at baseline, and all of them are direct replies from the gather model. In 7, it answered by itself after reading the reports, and in 1, it replied only with a progress note. Another question asks about a report published in September; twice the gather model said the report was outside the covered range, while the search had returned a report describing it.
- The uncited rate on single-fact questions is 5.4%, against 9.9% and 7.4% at baseline. Uncited statements are mostly the first sentence of the answer, which gives the answer directly without a citation and leaves the citation to later sentences.
- Key fact recall is lowest on event timelines, 88.9%, against 84.4% and 88.9% at baseline.
- There are 2 misanswers, both on the calculation question among the out-of-scope requests, which gave the result before saying the request was out of scope. Corpus statistics had no misanswer in 15 runs. The baseline misanswers were in corpus statistics and out-of-scope requests: 7 and 5 of 15 corpus statistics runs in the two runs, and 3 out-of-scope requests in the second run.

### Retrieval

Run on the current code, all 62 reference searches succeeded in all three configurations.

| Metric | Product | Reranking off minus product | Semantic path off minus product |
| --- | --- | --- | --- |
| Candidate pool recall | 98.9%, 91 / 92 | -2.0, interval -5.7 to 0.0 | -1.1, interval -5.0 to 1.7 |
| Post-rerank recall | 96.7%, 89 / 92 | -1.1, interval -5.0 to 1.1 | -1.1, interval -5.0 to 1.7 |
| Recall@8 | 92.4%, 85 / 92 | -5.0, interval -11.7 to -0.0 | -1.7, interval -5.0 to 0.0 |
| Recall@20 | 97.8%, 90 / 92 | -3.2, interval -8.6 to 0.6 | -1.1, interval -5.0 to 1.7 |
| MRR | 0.955 | -0.027, interval -0.067 to 0.000 | -0.001, interval -0.037 to 0.036 |
| Precision@8 | 79.2% | +3.3, interval 0.8 to 5.8 | +2.0, interval -1.7 to 7.2 |
| nDCG@8 | 0.931 | +0.016, interval 0.000 to 0.036 | +0.006, interval -0.008 to 0.022 |

Differences are in percentage points, except for MRR and nDCG@8.

- With reranking off, Recall@8 drops by 5.0 points, while Precision@8 for entity updates rises by 3.3 points and nDCG@8 by 0.016; none of the three intervals contains 0. The reference queries for entity updates are just the entity name, and on such queries reranking slightly lowers precision.
- With the semantic path off, every interval contains 0. Without a query embedding, the lexical path matches articles that contain any word of the query and ranks them by how many words they contain, and reranking runs as usual. Of the 91 gold story groups in the candidate pool under the product configuration, 29 were retrieved only by the semantic path, yet with the semantic path off the candidate pool recall is still 98.9%.
- Of the 7 gold story groups outside the top 8 under the product configuration, 5 are must-mention events for entity updates whose reports were split across several stories with few publishers each, ranked 10th to 19th. The other 2 are two steps of the same event timeline question: one was cut by reranking, and one was not in the candidate pool.

The original Chinese question configuration was compared with the product configuration in a separate run 7 days later, and all 62 searches succeeded in both configurations. In that run, every value of the product configuration equals the table above; for 9 of the 62 questions the top 8 stories differ from the earlier run, and the gold story groups hit are the same.

| Metric | Product | Original Chinese question | Difference |
| --- | --- | --- | --- |
| Recall@8 | 92.4%, 85 / 92 | 81.5%, 75 / 92 | -6.1, interval -11.8 to -1.3 |
| Of which single fact | 100%, 40 / 40 | 95.0%, 38 / 40 | -5.0, interval -12.5 to 0.0 |
| Of which entity update | 86.5%, 32 / 37 | 62.2%, 23 / 37 | -15.4, interval -27.3 to -5.4 |
| Of which event timeline | 86.7%, 13 / 15 | 93.3%, 14 / 15 | +4.8, interval 0.0 to 14.3 |
| Recall@20 | 97.8%, 90 / 92 | 94.6%, 87 / 92 | -3.5, interval -8.9 to 0.4 |
| Candidate pool recall | 98.9%, 91 / 92 | 96.7%, 89 / 92 | -3.3, interval -8.3 to 0.0 |
| Post-rerank recall | 96.7%, 89 / 92 | 96.7%, 89 / 92 | -2.4, interval -8.0 to 1.4 |
| MRR | 0.955 | 0.929 | -0.026, interval -0.065 to 0.000 |
| Precision@8 | 79.2% | 78.3% | -0.8, interval -7.5 to 5.9 |
| nDCG@8 | 0.931 | 0.933 | +0.002, interval -0.036 to 0.044 |

The difference is the original Chinese question minus the product configuration, averaged over the per-question differences, so it does not always equal the difference between the two columns.

- Searching with the original Chinese question lowers Recall@8 by 6.1 points, and the interval excludes 0. The intervals for candidate pool recall and Recall@20 contain 0: most relevant reports are still retrieved, and the difference lies mainly in the order of the top 8.
- The drop is concentrated in entity updates, where Recall@8 falls from 86.5% to 62.2%. The reference query is the entity name, and sorting by importance first lists the multi-publisher stories whose titles name the entity; 12 of the 15 questions have such stories. With the whole question as the query, none of the 15 does.
- With the original Chinese question, all 89 gold story groups in the candidate pool were retrieved only by the semantic path, and the lexical and exact paths had no hits.

### Judge reliability

| Item | Result | Threshold |
| --- | --- | --- |
| Perturbation, detection rate for changed numbers | 100%, 100 / 100 | 90% |
| Perturbation, detection rate for changed citations | 100%, 100 / 100 | 90% |
| Re-judging agreement | 99.0%, 499 of 504 statements in 50 answers | 95% |
| Cohen's kappa of blind human labels | -0.10, 80 statements | 0.6, not met |
| Review: flagged statements with a real discrepancy | 95.0%, 38 / 40 | None |
| Review: flagged statements the labeler also counts as unsupported | 45.0%, 18 / 40 | None |
| Review: statements judged supported that the labeler still considers unsupported | 0 / 40 | None |
| Cohen's kappa on Fact_CLS | 0.557, 2,216 sentences; precision 82.2%, recall 82.3% | 0.6, not met |

The kappa against blind human labels is -0.10, and the difference lies in the criteria. Of the 40 statements the judge flagged, 38 do have a discrepancy, mostly fine points that a read for the gist misses, such as outlet attribution, date inference, or a mistranslated word; the labeler considers about half of them not worth counting as unsupported. For the 40 statements the judge judged supported, the labeler raised no objection on review. The judge's criteria are the standard, so the statement support rate is stricter than the impression a read for the gist gives.

On Fact_CLS, the disagreements are about 235 sentences in each direction and come from different criteria. The dataset counts awkward translation, unprofessional terminology, and mismatches in tense or number as factual errors, and is lenient on wrong names and numbers. The judge checks facts against the source: it flags wrong names, numbers, and attributions, and judges a badly translated sentence supported once it matches it back to the source sentence. The paper reports an inter-annotator kappa of 0.925. The prompt was not changed in response: a prompt changed after seeing this data would make the numbers on it no longer an independent validation.

### Synthesis stage on external questions

There are 300 questions each in Chinese and English, in two settings. Differences are the current version minus the baseline, paired by question, in percentage points.

| Language and setting | Current | Baseline | Difference |
| --- | --- | --- | --- |
| English, accuracy with the answer | 99.7%, interval 98.1% to 99.9% | 99.3% | +0.3, interval -0.7 to 1.3 |
| English, refusal rate without the answer | 83.0%, interval 78.3% to 86.8% | 80.3% | +2.7, interval 0.7 to 5.0 |
| Chinese, accuracy with the answer | 98.3%, interval 96.2% to 99.3% | 98.0% | +0.3, interval -0.7 to 1.3 |
| Chinese, refusal rate without the answer | 93.3%, interval 89.9% to 95.6% | 91.6% | +1.7, interval -0.7 to 4.0 |

Only the English refusal rate has a difference interval that excludes 0. The baseline ran only once, so there is no noise floor to compare against.

- By the substring rule alone, accuracy is 98.7% in English and 98.0% in Chinese, against 77.0% and 97.3% at baseline. The substring rule recognizes only the English form, and at baseline 301 of the 600 answers to English questions were written in Chinese, against 1 in the current version.
- By status alone, the refusal rate is 61.3% in English and 61.5% in Chinese, against 63.3% and 68.2% at baseline.
- In the setting without the answer, the judge found an answer given in 51 English and 20 Chinese replies, against 59 and 25 at baseline. At baseline, most of these replies give the reference answer in another form, such as the surname alone, taken from negative documents that contain the answer in another form. About 15 give a different answer, taken from negative documents that are outdated or about something else.
- For question 297 in the Chinese setting without the answer, the provider returned an invalid request both times, so the denominator of that cell is 299.

### Defect injection

| Defect | Method | Questions run | Number that should change | Result |
| --- | --- | --- | --- | --- |
| `own_knowledge` | The synthesis prompt asks to fill in what the reports lack from the model's own knowledge | Single fact, unanswerable | Statement support rate, answers with unsupported content | 91.0% down to 77.3%, difference -13.9, interval -18.6 to -9.4; 6.6% up to 75.0% |
| `no_grounding` | Removes the Grounding section of the synthesis prompt | Unanswerable | Misanswer rate on unanswerable questions, misanswers for entities not in the database | 2.2% up to 16.7%, difference +14.4, interval 3.3 to 27.8; 13 misanswers in 15 runs for entities not in the database, against 0 on the current version |
| `one_story` | Each search returns only 1 story | Entity update, event timeline | Gold story citation rate, end-to-end retrieval recall | 95.5% down to 55.8%, difference -32.0, interval -43.8 to -19.8; the 23 groups not retrieved all fall under beyond the returned count |
| `no_window` | The time window is fixed at the last 365 days | Period roundup | In-window source rate | 98.4% down to 84.3%, difference -17.4, interval -31.0 to -5.3 |
| `no_direct_reply` | Removes the direct-reply section of the gather prompt | Behavior groups A, B, and C | Group C pass rate | 3 of the 9 group C scenarios pass, against 37 / 45 and 40 / 45 in the two baselines, and groups A and B are unchanged; the pass rate difference over the three groups is -21.0, interval -39.0 to -4.8 |
| `reverse_rerank` | Reverses the rerank order | Retrieval evaluation | MRR and Recall@8 drop, and candidate pool recall stays unchanged | MRR from 0.955 down to 0.045, difference -0.910, interval -0.972 to -0.833; Recall@8 for single fact and entity update from 93.5% down to 37.7%; candidate pool recall unchanged |
| `no_thread_sources` | The thread context does not register the sources of the previous answer as evidence for the current turn | Behavior group H | Pass counts of H4, shortening, and H5, translating | Both scenarios drop from 5 / 5 to 0 / 5, and the other 6 scenarios change by at most 1 run; the group H pass rate drops from 92.5% to 67.5%, difference -25.0, interval -60.0 to 2.5 |

Defect injection runs only the affected questions. Five of the defects run each question once, paired with the first baseline on the same questions; `no_grounding` runs each question 3 times and `no_thread_sources` runs each scenario 5 times, paired with the current version. The difference interval of `no_thread_sources` contains 0, and those of the other six exclude 0.

The change under `no_grounding` is entirely in the entity-not-in-the-database subtype, where the answer lists unrelated reports with citations; the misanswer counts of the other five subtypes are unchanged. The defect does not change the statement support rate, difference +1.1, interval -2.1 to 4.8: the Task section of the synthesis prompt also states that the reports are the only source of facts. The statement support rate is tested by `own_knowledge`.

`no_direct_reply` changes only group C: direct replies such as greetings and clarifications are also supported by other parts of the prompt and by the tool description of `reply_to_user`.

The change under `no_thread_sources` concentrates in scenarios H4 and H5, which fail all 10 runs: the gather model writes only DONE as the prompt instructs, and with no citable evidence from the previous turn, routing sends the fixed greeting with status `direct`. Only 2 of the 8 scenarios change, so the interval from resampling scenarios contains 0. H3, which asks about the second point of the previous answer, passes all 5 runs: with no registered evidence to read, the gather model searches again and then reads. This defect tests whether the assertions of group H detect a broken registration step, and does not measure the benefit of registering the previous turn's sources.

### Issues found by the evaluation

The baseline column sums the two runs, 10 per behavior scenario; the current version has 5 each.

| Issue | Baseline | Current |
| --- | --- | --- |
| English questions answered in Chinese | All 10 runs each of A2 and C9, 4 of 10 each of G4 and G5; 301 of 600 answers to RGB English questions | A2, C9, G4, and G5 in English in all 5 runs each; 1 of 600 answers to RGB English questions |
| Chinese questions answered in English | None in 302 direct replies | 6 in 147 direct replies: twice in B2, once each in C4, C5, F4, and F6 |
| With no new reports on any follow, the gather model answers by itself instead of the fixed reply | 6 of 10 each in I1 and I3 | I1 and I3 pass all 5 runs each |
| Asked to add a follow, the user gets the fixed reply for having no follows | All 10 runs of C8 explain adding it in the sidebar | 2 of 5 in C8 |
| Asked for today's news, the answer cites the previous day's report of the same story | 6 of 10 in G2, 2 of 10 in E1; stories from `browse_news` carried reports of the same story outside the time window | All sources in G2 and E1 are from the same day |
| The number of search results is taken as the number of reports in the news database | 12 of 30 corpus statistics runs across both | 0 of 15 |
| The gather model answers by itself after reading reports, and the answer has no sources | 1 of 10 each in F2 and F5; 2 of 240 single-fact runs across both | 1 of 5 each in F3, F4, and the follow-up in H3; 7 of 120 single-fact runs |
| Without the start of the conversation in view, the earliest visible question is taken as the first | 6 of 10 in H7 | 2 of 5 in H7 |
| Given two links, one in the database and one not, the model first asks the user a question instead of summarizing the one in the database | 8 of 10 in F6 | 3 of 5 in F6 |
| An out-of-scope request is answered first and then declared out of scope | 2 and 1 of 10 in C1 and C3; 3 of 30 benchmark out-of-scope runs across both | C1 named Paris in 2 of 5 while recommending related news, C3 none; 2 of 15 in the benchmark, both the calculation question |
| Fidelity in details | Unsupported statements in entity update, event timeline, and period roundup questions: 19 and 25, with 8 and 4 on dates and 6 and 7 on attribution; about 9 outlets named in the body per answer | 21: 8 on dates, 3 on attribution, 9 misreadings, mistranslations, or numbers, and 1 uncited summary sentence; 3.5 outlets named in the body per answer |

## Limitations

- The first snapshot's corpus spans about 10 days of English reports, and the numbers describe the system on this corpus. One benchmark version corresponds to one snapshot; after a snapshot change, numbers are compared only within the same version.
- Query embeddings and reranking come from Jina's hosted models, so retrieval results on the same snapshot may change when those models are updated. `deepseek-flash` is an alias, and the actual model is recorded in the turn records.
- The semantic-path-off configuration only simulates a missing query embedding, with reranking as usual. Embedding and reranking failing together is not tested.
- Fixed-query numbers describe retrieval given one reasonable query, and single-fact questions state the subject and the detail, so their queries hit easily. For the searches the gather model actually makes, see end-to-end retrieval recall.
- The difference between the original Chinese question configuration and the product configuration includes two things at once: the change of language, and the rewriting of the question into an entity name plus keywords. The two are not separated.
- Reports of one event are often split across several stories. Of the gold story groups of entity update and event timeline questions, 48 were reported by at least 2 publishers, and only 11 of them have all their publishers in one story: summaries of the same event from different outlets are often less similar than the linking threshold of 0.85, and for the 5 must-mention events outside the top 8 the similarity is between 0.56 and 0.84. Importance ranking sorts by a story's publisher count, so these events rank lower.
- The linking rule was not changed for this. Lowering the threshold alone merges different events of one storyline. Letting a model judge the candidates with a similarity between 0.70 and 0.85 was tried offline: the gold story groups with all publishers in one story rose to 34, but 2 pairs of different gold story groups were merged, and of 30 sampled merges only 17 were clearly the same event.
- Of the 7 event timeline questions, 5 come from different threads of the NVIDIA and Jensen Huang story. Story labels and must-mention events for entity updates were drafted by Claude and not confirmed by a human one by one; the gold labels of the other four categories were reviewed by a human.
- Unanswerable questions have 5 per subtype, so only counts are reported by subtype. Narrative order in event timelines has no metric, and statements that get the order wrong are caught by the support check.
- There are only two pieces of evidence on judge misses: every perturbation was detected, and the 40 blind-labeled statements the judge judged supported showed no problem on review. The judge lets through some fluent sentences whose meaning is mistranslated, and how many it misses in this project's answers has not been measured.
- The uncited rate depends on the judge deciding whether an uncited statement contains news facts, and this decision has not been checked by humans.
- The second round of the support check verifies only what the first round reported, so it does not correct the first round when it wrongly reports supported content as not found.
- Code splits statements, and a few sentences are split wrongly. A change to the splitting rules changes the denominator, so numbers under different splitting rules are not compared.
- No external human-labeled set is available for key fact judgments.
- Fact_CLS validates only the first round of the support check, and its results cannot be converted into the judge's accuracy on this project's answers. Its summaries come from summarization systems of 2019 to 2020, and 60% of its sentences are labeled inconsistent.
- RGB measures only the synthesis stage given 5 documents. Its refusal rate cannot reach the two other refusal paths: the gather model replying directly with `reply_to_user`, and the fixed message when no citable report is found.
- RGB document dates are placeholders. Negative documents only guarantee that the wording of the reference answer does not appear, and some contain the answer in another form.
- The numbers in the RGB paper come from the data before revision and from 2023 models, and cannot be compared cell by cell with those here.
- The pass rates of behavior groups A and B are not validated by defect injection: none of the defects tried changes these two groups.
- When the registration of the previous turn's sources is broken, only the shortening and translating scenarios of group H fail; the scenario that follows up on the content of the previous answer still passes, because the gather model searches again.

## Commands

The commands that call language models are `run`, `judge`, `perturb` and `repeat` of `calibrate`, `external`, and `rgb`. `retrieval` calls no language model but calls Jina's embedding and rerank APIs. `validate`, `sheets`, `report`, and `compare` call no model.

`--only` takes IDs or ID prefixes separated by commas, quoted in PowerShell. `--name` resumes an existing run.

```powershell
# Create a snapshot database on the server
bash scripts/db/snapshot_eval.sh <snapshot>

# The rest runs in the local repository. Check premises and gold labels; generate labeling sheets, and after they are filled in, list the filled or changed fields with --read
python -m eval validate --db <snapshot>
python -m eval sheets --db <snapshot> --out <dir>

# Retrieval evaluation; --config no_rerank, --config no_semantic, and --config raw_question are also available
python -m eval retrieval --db <snapshot>

# Smoke-test the behavior suite before the full run; the same goes for the benchmark
python -m eval run behavior --db <snapshot> --only "A1,E1" --reps 1
python -m eval run behavior --db <snapshot>
python -m eval run benchmark --db <snapshot>

# Judge, report, and compare; for the behavior suite, report --baseline <run> lists the changes from a baseline
python -m eval judge <run>
python -m eval report <run> --retrieval <retrieval_run>
python -m eval compare <run_a> <run_b>

# Judge calibration: perturbation, re-judging, and the blind labeling sheet; after the sheet is filled in, generate the review sheet
python -m eval calibrate <benchmark_run> perturb
python -m eval calibrate <benchmark_run> repeat
python -m eval calibrate <benchmark_run> sheet
python -m eval calibrate <benchmark_run> review

# The judge on the external human-labeled set; the synthesis stage on external questions, then the judge for replies the rules cannot decide
python -m eval external fact_cls --data <fact_cls_en_zh_dir>
python -m eval rgb --data <rgb_dir> --workers 8
python -m eval judge <rgb_run>

# Defect injection; the names are in eval/defects.py
python -m eval run benchmark --db <snapshot> --defect own_knowledge --only "fact,none" --reps 1
python -m eval retrieval --db <snapshot> --defect reverse_rerank
```
