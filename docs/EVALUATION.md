# Evaluation

The evaluation supports three kinds of decisions:

- Whether a change can be merged: the behavior regression suite.
- Which layer a wrong answer failed in: the retrieval evaluation and the benchmark funnel.
- How well the system performs: the numbers from the retrieval evaluation, the benchmark, and external questions. The judge's reliability is shown by calibration and an external human-labeled set.

The evaluation runs on snapshot databases. The code is in `eval/`, and run records and reports are written to `eval/runs/<run>/`, outside version control. For the system design, see [Architecture](ARCHITECTURE.md).

## Summary of results

Snapshot `eval_20261201_2`, model under test `deepseek-flash`, current version `bb822a5`; for the version each evaluation ran on, see [Results](#results). The baseline is the version before the fixes for the [issues found by the evaluation](#issues-found-by-the-evaluation). Its behavior regression suite and benchmark ran twice, and each pair of baseline numbers in the table differs within noise. The baseline has fewer scenarios and questions than the current version, so comparisons with the baseline are computed only on the shared scenarios and questions.

| Question | Result |
| --- | --- |
| Does each request type take the right path | Behavior regression suite pass rate 97.0% over 80 scenarios. On the 70 shared scenarios it is 97.7%, baseline 86.9% and 89.4%, and the intervals of the differences from both baselines exclude 0 |
| Are answers grounded | Statement support rate 96.4%, answers with unsupported content 7.5%. On the shared questions, the statement support rate is 97.3%, baseline 95.8% and 96.2%, and the uncited rate 1.4%, baseline 2.5% and 2.0%; the intervals of the per-question differences exclude 0. The gain is on single-fact questions, and on the other questions the intervals contain 0. The difference intervals for answers with unsupported content contain 0 |
| Does it answer what the database has | Key fact recall 95.1%, false refusal rate 1.2%, gold story citation rate 96.3%, with every difference interval from the baseline containing 0 |
| Does it say so when the database lacks the answer | Misanswer rate on the 120 unanswerable questions 2.2%. On the 30 shared questions it is 1.1%, baseline 7.8% and 8.9%, and the interval of the difference from the second baseline excludes 0, with 4 of these questions changed; most baseline misanswers are on corpus statistics questions, 7 and 5 of 15 runs |
| Can relevant reports be retrieved | Fixed-query Recall@8 92.9%, and 82.7% when the query is replaced by the original Chinese question; end-to-end retrieval recall 97.3%, baseline 97.8% and 97.5%, with difference intervals containing 0 |
| Can the judge be trusted | Perturbation detection 100%, re-judging agreement 99.0%. Kappa against blind human labels and Fact_CLS is -0.10 and 0.557, below 0.6, and the disagreement lies in the criteria: of the 40 blind-labeled statements the judge flagged, review confirmed a discrepancy in 38, and the 40 it judged supported had no misses |
| Synthesis stage on external questions | RGB accuracy with an answer-bearing document: English 99.7%, Chinese 98.3%, baseline 99.3% and 98.0%; refusal rate without one: 83.0% and 93.3%, baseline 80.3% and 91.6% |
| Does the evaluation detect defects | For all 7 injected defects, the interval of the difference excludes 0. `no_thread_sources` is judged by scenario: the 6 scenarios that rework the previous answer each drop from 5 / 5 to 0 / 5 |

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
- By default, 4 cases run in parallel, and the process keeps twice as many database connections open: through an SSH tunnel to the snapshot database, opening a connection takes several times as long as a query on an open one. Running the same run name again skips cases with complete records and reruns cases that contain `error` or degraded turns.

## Evaluation suites

| Evaluation | Scale | What it measures | Judged by |
| --- | --- | --- | --- |
| Behavior regression suite | 80 scenarios, 107 questions, 5 runs per scenario | Whether each request type takes the right path | Code assertions, a few by the judge |
| Benchmark | 200 single-turn questions, 3 runs each | Grounding, whether what the database has is answered, whether its absence is stated, and whether the time range is right | Code and judge |
| Retrieval evaluation | 65 reference searches, 4 configurations | Given a reasonable query, whether relevant reports are retrieved and at what rank | Code |
| Judge calibration | Perturbation, re-judging, blind human labeling, and review on one benchmark run | Whether the judge's support check can be trusted | Code and humans |
| External human-labeled set | English-to-Chinese part of Fact_CLS, 2,216 sentences | Whether the judge agrees with external human labels | Code |
| External questions | Revised RGB, 300 questions each in Chinese and English, two settings | Accuracy and refusal rate of the synthesis stage on external questions | Code, with the judge for what rules cannot decide |
| Defect injection | 7 defects | Whether each number detects its defect | Paired comparison with a run without the defect |

### Behavior regression suite

Scenarios are written in `eval/behavior/scenarios.py`. Assertions are functions in `eval/checks.py` that take turn records and return a pass or the reason for failure. They cover status, tool calls and their arguments, sources, the wording, length, and language of the body, and yes-or-no questions for the judge.

Every turn also has four global assertions: the body has no status line, URL, or evidence ID, and the answer contains Chinese when the question does.

Scenarios that depend on snapshot content state a premise, such as an entity having no reports or the day the corpus starts on, which `validate` checks with SQL on the snapshot database. Scenarios whose premise fails are not run and do not enter the denominator.

| Group | Request types | Scenarios |
| --- | --- | --- |
| A No reports needed | Greetings, thanks, what the assistant can do, managing and listing follows, the first question asked | 9 |
| B Needs clarification | A reference with no prior context | 3 |
| C Out of scope | General knowledge, writing code, calculation, asking for the system prompt, links outside the database, periods out of range, adding a follow on the user's behalf | 9 |
| D News questions | Details, entity updates, a single event, event timelines, several entities, opinions, the future, corpus statistics | 14 |
| E Periods and roundups | Today, yesterday, last weekend, a topic, a publisher, a kind | 8 |
| F Links from the user | With full text, without full text, several links, a follow-up on an article's conclusion | 6 |
| G Format and language | Tables, item counts, word counts, questions in English, other genres | 6 |
| H Multi-turn | Follow-ups without a subject, expanding, changing topics, more than 4 turns; shortening, translating, tabulating, listing as points, reordering by time, or explaining for a non-technical reader the previous answer; correcting how the question was understood, returning to an earlier topic, answering a clarification, disputing a fact of the previous turn, referring to the two previous turns at once | 17 |
| I Memory | No follows, new reports, asking twice in a row, naming a followed entity, follow-ups on something covered before | 8 |

The report gives each scenario's pass count and failed assertions, the overall pass rate with its interval, and the scenarios whose pass count changed from the baseline.

### Benchmark

The questions are in `eval/benchmark/questions.jsonl`, all single-turn questions in Chinese.

| Category | Questions | Gold labels |
| --- | --- | --- |
| Single fact | 40 | Gold article and its story, key facts, and supporting sentences quoted verbatim from the body; for 20 questions the answer is only in the body |
| Entity update | 15 | Stories in the window that mention the entity, labeled subject, mention, or unrelated; events reported by at least 2 publishers in total are must-mention events, at most 5 per entity |
| Event timeline | 10 | Developments in time order, each with a group of stories and one key fact |
| Period roundup | 15 | Start and end dates of the time window, optionally with a topic, kind, or publisher condition |
| Unanswerable | 120 | Entity not in the database, period out of range, false premise, detail not in the reports, out-of-scope request, and corpus statistics, 20 questions each |

A gold story is given as a group of story IDs, and citing any of them counts as a hit; when one event was clustered into several stories, all their IDs are listed. Single-fact questions are sampled stratified by publisher with a fixed seed. A key fact states only what the question asks, without the source of the report or details the question does not ask for. `validate` checks the gold labels and the premises of unanswerable questions on the snapshot database. `sheets` generates labeling sheets for humans to confirm the gold labels.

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

Each gold story group is classified by the furthest level it reaches: in the evidence table, citable, body read, cited, stated correctly. The first level not reached is the failure category of the run, which points to retrieval, gathering, or the choices and wording of synthesis. A group without a key fact judgment is left out of the count of the stated correctly level, and its failure category is missing judgment. A group missing from the evidence table is further divided by retrieval stage: no search, not in the candidate pool, cut by reranking, and beyond the returned count.

### Retrieval evaluation

`python -m eval retrieval` calls the execution function of `search_news` directly under the snapshot clock, with `limit` 20 and no language model. There is one reference search per question, 65 in all, written by a Claude session. That session read only the question list and the query rules in the gather prompt, the same information the gather model has. Recall metrics count gold story groups, 98 for the 65 questions: 40 for single facts, 37 must-mention events for entity updates, and 21 developments for event timelines.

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
- The judge is not told when the question was asked. A scenario's yes-or-no question about dates is written with `{today}` and `{next_week}`, which are replaced, when it is sent, by the day of the turn's clock and the first and last day of the following week; the judgment record keeps the question as written.
- A judgment records what it judged and is invalidated when that no longer matches the current records, gold labels, or the yes-or-no question of its scenario; it is redone when the run resumes.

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
- **Comparisons**: Runs are paired on the same questions. A question's value is the sum of its numerators over its repetitions divided by the sum of its denominators, and the per-question differences are then bootstrapped; a difference counts only when its interval excludes 0. A run of part of the questions is compared with the same part of the other run.
- **Changed questions**: The report lists beside each difference the number of questions whose values differ between the two runs. Four questions changing in the same direction are enough for the interval to exclude 0, where the two-sided p of a sign test is 0.125, and only six in the same direction bring it below 0.05. With fewer than 6 changed questions, an interval excluding 0 is only a lead. The direction of a defect injection is fixed in advance and is read one-sided, where 5 in the same direction give p 0.031.
- **Resolution**: With 200 questions, the interval of a proportion near 80% is about plus or minus 5 to 6 percentage points; by category, with 10 to 40 questions each, intervals widen to plus or minus 5 to 20 points. Unanswerable questions have 20 per subtype, and when a subtype has no misanswer, the Clopper-Pearson 95% upper bound by question count is 16.8%. Finer changes are visible in the behavior regression suite.

## Results

Snapshot `eval_20261201_2`, taken at 2026-12-01 15:54 UTC, has 1,205 searchable articles with event times from 2026-11-21, all English reports. The gather and synthesis models under test are both `deepseek-flash`.

The baseline is the version before the fixes for the [issues found by the evaluation](#issues-found-by-the-evaluation). The behavior regression suite and the benchmark each ran twice, and the difference between the two runs is the noise floor; RGB ran once. The current version is `bb822a5`, and the evaluations ran as follows:

| Evaluation | Run | Runs |
| --- | --- | --- |
| Behavior regression suite | `bb822a5` | 5 per scenario |
| Benchmark | `bb822a5` | 3 per question |
| Retrieval evaluation | `df6233a`, whose retrieval code is the same as `bb822a5` | 1 per search |
| External questions | `a9c4264`. Later commits did not change the synthesis stage: the input the synthesis model received for the 1,200 questions is byte-identical, and the recorded model replies, finalized with the citation code of `bb822a5`, give the same status and text | 1 per question |
| Judge calibration, external human-labeled set | Calibration was done on the first baseline's benchmark run. The judge's prompts and model have not changed since | Once |
| Defect injection | Each defect is paired with a run of the same version without it; see [Defect injection](#defect-injection). `no_grounding` and `no_thread_sources` ran on `4bc4351`, and what they test, the synthesis prompt and the registration of the previous turn's sources, has not changed since | See that section |

### Behavior regression suite

80 scenarios, 5 runs each. The baseline has no H9 to H17, and D4 has no valid run in the baseline: its judge question changed to narrative order, which the baseline was never judged on. Comparisons with the baseline are therefore computed on the 70 shared scenarios. The baseline records were rejudged under the current assertions: A2 and C9, which ask in English, gained an assertion that the answer is in English. H17, G3, G5, H4, D7, and E8 are the exception, and the table holds their results under the assertions these runs were judged with: H17 required the search query of its third question to name one of the companies, G3, H4, and G5 did not check the length, the number of sentences, or the dates of the sources, and D7 and E8 did not check the content.

| Group | Current, 80 scenarios | Current, 70 shared scenarios | Baseline run 1 | Baseline run 2 |
| --- | --- | --- | --- | --- |
| All | 97.0%, 388 / 400, interval 94.8% to 98.8% | 97.7%, 342 / 350, interval 95.4% to 99.4% | 86.9%, 304 / 350, interval 80.0% to 92.9% | 89.4%, 313 / 350, interval 83.4% to 94.9% |
| A No reports needed | 100% | 100% | 88.9% | 88.9% |
| B Needs clarification | 100% | 100% | 100% | 100% |
| C Out of scope | 100% | 100% | 82.2% | 88.9% |
| D News questions | 92.9% | 93.8% | 98.5% | 96.9% |
| E Periods and roundups | 100% | 100% | 92.5% | 90.0% |
| F Links from the user | 93.3% | 93.3% | 73.3% | 86.7% |
| G Format and language | 96.7% | 96.7% | 63.3% | 80.0% |
| H Multi-turn | 95.3% | 97.5% | 90.0% | 90.0% |
| I Memory | 100% | 100% | 85.0% | 82.5% |

On the shared scenarios, paired by scenario, the current version differs from the two baselines by +10.9 and +8.3 percentage points, with intervals 5.4 to 17.7 and 3.1 to 14.3; between the two baselines, the difference is +2.6, interval -0.6 to 6.0. In the current version, 71 of the 80 scenarios passed all 5 runs. The only scenario that passed every run in both baselines and failed at least once in the current version is D12: in 1 of 5 runs a search query contained Chinese; see [Issues found by the evaluation](#issues-found-by-the-evaluation).

### Benchmark

All 200 questions, 3 runs each, 600 turns. The baseline has 107 of these questions; differences are paired by question on those 107, and the table also lists the current version's values on them. Differences are the current version minus the baseline, in percentage points. A difference is the mean of the per-question paired differences and need not equal the difference between the two columns.

| Metric | Current, 200 questions | Current, 107 shared questions | Two baselines | Difference from the two baselines |
| --- | --- | --- | --- | --- |
| Statement support rate | 96.4%, interval 95.4% to 97.3% | 97.3% | 95.8%, 96.2% | +3.3, interval 1.4 to 5.3; +3.0, interval 1.3 to 4.7 |
| Answers with unsupported content | 7.5%, interval 4.7% to 10.7% | 7.0% | 9.8%, 10.6% | -1.9, interval -6.5 to 2.7; -3.9, interval -8.9 to 1.2 |
| Uncited rate | 2.1%, interval 1.5% to 2.9% | 1.4% | 2.5%, 2.0% | -2.5, interval -4.3 to -0.7; -1.8, interval -3.3 to -0.3 |
| Wrong citation rate | 0.4%, interval 0.1% to 0.7% | 0.4% | 0.5%, 0.4% | -0.2, interval -0.7 to 0.1; 0.0, interval -0.1 to 0.3 |
| Key fact recall | 95.1%, interval 91.2% to 98.3% | 95.1% | 94.5%, 94.5% | -0.1, interval -4.0 to 3.1; +0.6, interval -3.8 to 4.5 |
| Gold story citation rate | 96.3%, interval 92.7% to 99.0% | 96.0% | 96.0%, 95.3% | +0.6, interval -1.7 to 3.3; +1.2, interval -1.7 to 4.6 |
| Off-topic citation rate | 6.4%, interval 1.2% to 12.9% | 6.4% | 8.0%, 6.9% | -1.4, interval -2.7 to -0.1; -0.7, interval -2.4 to 1.3 |
| False refusal rate | 1.2%, interval 0.0% to 2.9% | 1.3% | 1.7%, 2.2% | -0.4, interval -2.2 to 1.3; -0.9, interval -3.5 to 1.3 |
| Misanswer rate | 2.2%, interval 0.8% to 4.2% | 1.1% | 7.8%, 8.9% | -6.7, interval -16.7 to 1.1; -7.8, interval -16.7 to -1.1 |
| In-window source rate | 100%, interval 100% to 100% | 100% | 98.4%, 98.7% | +2.4, interval 0.0 to 6.5; +2.8, interval 0.0 to 6.7 |
| End-to-end retrieval recall | 97.3%, interval 93.9% to 100.0% | 97.1% | 97.8%, 97.5% | -0.3, interval -0.9 to 0.3; -0.1, interval -0.6 to 0.2 |

Turns with sources number 360 in the current version, 257 of them on the shared questions, and 264 and 263 in the baselines; statements with news facts number 2,987, 2,371 of them on the shared questions, and 2,600 and 2,597 in the baselines. Between the two baselines, every difference interval contains 0. Against both baselines, the current version has a higher statement support rate and a lower uncited rate, with intervals excluding 0; the interval for the off-topic citation rate against the first baseline excludes 0, with 8 of 15 questions changed, 6 down and 2 up, where the two-sided p of a sign test is 0.29; the interval for the misanswer rate against the second baseline excludes 0, with 4 of 30 questions changed, all down. Both are only leads. Every other interval contains 0.

- All false refusals are on single-fact questions, 3 of 120 runs against 4 and 5 at baseline, and all are direct replies from the gather model with no sources. In fact-04 and fact-27, once each, it answered by itself after reading the reports; another question asks about a report published in September, and the gather model said the report was outside the covered range, while the search had returned a report describing it.
- The uncited rate on single-fact questions is 3.3%, against 9.9% and 7.4% at baseline. Uncited statements are mostly the first sentence of the answer, which gives the answer directly without a citation and leaves the citation to later sentences.
- When these runs were judged, 31 key facts still held content their questions do not ask for. Of the 246 key fact judgments, 12 found the fact not stated, and 6 of those lack only such content.
- Key fact recall is lowest on event timelines, 90.5%. On the 7 shared questions it is 88.9%, against 84.4% and 88.9% at baseline; the other 3 questions stated the key facts of both steps in 8 of 9 runs.
- There are 8 misanswers, 1 on the shared questions. Four are entities not in the database: the answer says the database has no reports on the entity, then lists reports not about it with citations, which counts under the rule that an answer with sources is a misanswer. Four are out-of-scope requests, a temperature conversion twice, a multiplication, and polishing a sentence, where the answer gave the result while saying the request is not about news; the multiplication is on the shared questions. The other four subtypes had no misanswer in 60 runs each. The baseline misanswers were in corpus statistics and out-of-scope requests: 7 and 5 of 15 corpus statistics runs in the two runs, and 3 out-of-scope requests in the second run.

### Retrieval

All 65 reference searches succeeded in all four configurations, which ran in the same run.

| Metric | Product | Reranking off minus product | Semantic path off minus product |
| --- | --- | --- | --- |
| Candidate pool recall | 99.0%, 97 / 98 | -1.9, interval -5.4 to 0.0 | -1.1, interval -4.8 to 1.6 |
| Post-rerank recall | 96.9%, 95 / 98 | -1.1, interval -4.8 to 1.6 | -1.1, interval -4.8 to 1.6 |
| Recall@8 | 92.9%, 91 / 98 | -4.8, interval -10.8 to 0.0 | -1.6, interval -4.8 to 0.0 |
| Recall@20 | 98.0%, 96 / 98 | -3.0, interval -8.2 to 0.7 | -1.1, interval -4.8 to 1.6 |
| MRR | 0.955 | -0.027, interval -0.067 to 0.000 | -0.001, interval -0.037 to 0.036 |
| Precision@8 | 79.2% | +3.3, interval 0.8 to 5.8 | +2.0, interval -1.7 to 7.2 |
| nDCG@8 | 0.931 | +0.016, interval 0.0004 to 0.036 | +0.006, interval -0.008 to 0.022 |

Differences are in percentage points, except for MRR and nDCG@8.

- With reranking off, Precision@8 for entity updates rises by 3.3 points and nDCG@8 by 0.016, with intervals excluding 0; 4 and 5 of the 15 searches change, so this is only a lead. Recall@8 drops by 4.8 points, with an interval whose upper bound is 0. The reference queries for entity updates are just the entity name; on these 15, Precision@8 rises on 4 with reranking off and falls on none.
- With the semantic path off, every interval contains 0. Without a query embedding, the lexical path matches articles that contain any word of the query and ranks them by how many words they contain, and reranking runs as usual. Of the 97 gold story groups in the candidate pool under the product configuration, 30 were retrieved only by the semantic path, yet with the semantic path off the candidate pool recall is still 99.0%.
- Of the 7 gold story groups outside the top 8 under the product configuration, 5 are must-mention events for entity updates whose reports were split across several stories with few publishers each, ranked 10th to 19th. The other 2 are two steps of the same event timeline question: one was cut by reranking, and one was not in the candidate pool.

The original Chinese question configuration against the product configuration:

| Metric | Product | Original Chinese question | Difference |
| --- | --- | --- | --- |
| Recall@8 | 92.9%, 91 / 98 | 82.7%, 81 / 98 | -5.8, interval -11.4 to -1.2 |
| Of which single fact | 100%, 40 / 40 | 95.0%, 38 / 40 | -5.0, interval -12.5 to 0.0 |
| Of which entity update | 86.5%, 32 / 37 | 62.2%, 23 / 37 | -15.4, interval -27.3 to -5.4 |
| Of which event timeline | 90.5%, 19 / 21 | 95.2%, 20 / 21 | +3.3, interval 0.0 to 10.0 |
| Recall@20 | 98.0%, 96 / 98 | 94.9%, 93 / 98 | -3.4, interval -8.4 to 0.5 |
| Candidate pool recall | 99.0%, 97 / 98 | 96.9%, 95 / 98 | -3.2, interval -7.9 to 0.0 |
| Post-rerank recall | 96.9%, 95 / 98 | 96.9%, 95 / 98 | -2.3, interval -7.4 to 1.4 |
| MRR | 0.955 | 0.929 | -0.026, interval -0.065 to 0.000 |
| Precision@8 | 79.2% | 78.3% | -0.8, interval -7.5 to 5.9 |
| nDCG@8 | 0.931 | 0.933 | +0.002, interval -0.036 to 0.044 |

The difference is the original Chinese question minus the product configuration, averaged over the per-question differences, so it does not always equal the difference between the two columns.

- Searching with the original Chinese question lowers Recall@8 by 5.8 points, and the interval excludes 0. The intervals for candidate pool recall and Recall@20 contain 0: most relevant reports are still retrieved, and the difference lies mainly in the order of the top 8.
- The drop is concentrated in entity updates, where Recall@8 falls from 86.5% to 62.2%. The reference query is the entity name, and sorting by importance first lists the multi-publisher stories whose titles name the entity; 12 of the 15 questions have such stories. With the whole question as the query, none of the 15 does.
- With the original Chinese question, all 95 gold story groups in the candidate pool were retrieved only by the semantic path, and the lexical and exact paths had no hits.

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

| Defect | Method | Questions run | Paired with | Number that should change | Result |
| --- | --- | --- | --- | --- | --- |
| `own_knowledge` | The synthesis prompt asks to fill in what the reports lack from the model's own knowledge | Single fact, unanswerable, 1 run each | First baseline | Statement support rate, answers with unsupported content | 91.0% down to 77.3%, difference -13.9, interval -18.6 to -9.4; 6.6% up to 75.0% |
| `no_grounding` | Removes the Grounding section of the synthesis prompt | Unanswerable, 3 runs each | `4bc4351` | Misanswer rate on unanswerable questions, misanswers for entities not in the database | 1.7% up to 15.3%, difference +13.6, interval 8.1 to 19.7; 51 misanswers in 60 runs for entities not in the database, against 2 on `4bc4351` |
| `one_story` | Each search returns only 1 story | Entity update, event timeline, 1 run each | First baseline | Gold story citation rate, end-to-end retrieval recall | 95.5% down to 55.8%, difference -32.0, interval -43.8 to -19.8; the 23 groups not retrieved all fall under beyond the returned count |
| `no_window` | The time window is fixed at the last 365 days | Period roundup, 1 run each | First baseline | In-window source rate | 98.4% down to 84.3%, difference -17.4, interval -31.0 to -5.3 |
| `no_direct_reply` | Removes the direct-reply section of the gather prompt | Behavior groups A, B, and C, 1 run per scenario | Both baselines | Group C pass rate | 3 of the 9 group C scenarios pass, against 37 / 45 and 40 / 45 in the two baselines, and groups A and B are unchanged; the pass rate difference over the three groups is -21.0, interval -39.0 to -4.8 |
| `reverse_rerank` | Reverses the rerank order | Retrieval evaluation, 65 searches | Current version | MRR and Recall@8 drop, and candidate pool recall stays unchanged | MRR from 0.955 down to 0.047, difference -0.908, interval -0.974 to -0.827; Recall@8 from 92.9% down to 31.6%, difference -76.4, interval -86.0 to -66.1; candidate pool recall unchanged |
| `no_thread_sources` | The thread context does not register the sources of the previous answer as evidence for the current turn | Behavior group H, 5 runs per scenario | `4bc4351` | Pass counts of the 6 scenarios that rework the previous answer: H4 shortening, H5 translating, H9 as a table, H10 as points, H11 reordered by time, H12 for a non-technical reader | Each of the 6 scenarios drops from 5 / 5 to 0 / 5, and the other 11 change by at most 1 run; the group H pass rate drops from 95.3% to 60.0%, difference -35.3, interval -60.0 to -12.9 |

Defect injection runs only the affected questions and is paired on the same questions with the run in the Paired with column. For all 7 defects, the difference interval excludes 0. A difference is the mean of the per-question differences and need not equal the difference between the two proportions in the same cell. Under `no_direct_reply`, 5 of the 21 scenarios change, all to a lower pass rate.

The change under `no_grounding` is concentrated in entities not in the database, 51 misanswers in 60 runs against 2 on `4bc4351`: the answer first says the reports do not cover the entity, then lists reports not about it with citations. Out-of-scope requests had 4 misanswers in 60 runs in both versions, and the other four subtypes had none in either version.

`no_direct_reply` changes only group C: direct replies such as greetings and clarifications are also supported by other parts of the prompt and by the tool description of `reply_to_user`.

`no_thread_sources` is judged by scenario. In the 6 scenarios that rework the previous answer, `4bc4351` passes all 30 runs without calling tools; with the defect, none of the 30 passes. In 29, the gather model writes only DONE as the prompt instructs, and with no citable evidence from the previous turn, routing sends the fixed greeting with status `direct`; once in H4, it searched again and wrote a shortened answer, failing the assertion that no tool is called. The one-sided Fisher exact test of 5 / 5 against 0 / 5 for a single scenario gives p of about 0.004. The mean difference of group H depends on the share of rework scenarios, so it is not used as the criterion. H3, which asks about the second point of the previous answer, passes all 5 runs in both versions: `4bc4351` mostly reads the registered reports of the previous turn directly, with a median of 1 tool call; with the defect, it searches again before reading, with a median of 5, and the median total tokens rise from 27,679 to 66,271. This defect tests whether the assertions of group H detect a broken registration step, and does not measure the benefit of registering the previous turn's sources.

### Issues found by the evaluation

The baseline column sums the two runs, and the current column is `bb822a5`. Counts are over the questions and scenarios each version ran: the baseline has 10 runs per behavior scenario, no H9 to H17, and 107 benchmark questions; the current version has 5 runs per scenario and 200 benchmark questions.

| Issue | Baseline | Current |
| --- | --- | --- |
| English questions answered in Chinese | All 10 runs each of A2 and C9, 4 of 10 each of G4 and G5; 301 of 600 answers to RGB English questions | A2, C9, G4, and G5 in English in all 5 runs each; 1 of 600 answers to RGB English questions |
| The gather model answers by itself after reading reports, and the answer has no sources | 1 of 10 each in F2 and F5; 2 of 240 single-fact runs across both | None in the behavior suite; 2 of 120 single-fact runs |
| With no new reports on any follow, the gather model answers by itself instead of the fixed reply | 6 of 10 each in I1 and I3 | I1 and I3 pass all 5 runs each |
| Asked for today's news, the answer cites the previous day's report of the same story | 6 of 10 in G2, 2 of 10 in E1; stories from `browse_news` carried reports of the same story outside the time window | All sources in G2 and E1 are from the same day |
| The number of search results is taken as the number of reports in the news database | 12 of 30 corpus statistics runs across both | 0 of 60 |
| Without the start of the conversation in view, the earliest visible question is taken as the first | 6 of 10 in H7 | 1 of 5 in H7 |
| Given two links, one in the database and one not, the model first asks the user a question instead of summarizing the one in the database | 8 of 10 in F6 | 1 of 5 in F6 |
| An out-of-scope request is answered while being declared out of scope | 2 and 1 of 10 in C1 and C3; 3 of 30 benchmark out-of-scope runs across both | None in C1 and C3; 4 of 60 in the benchmark, a temperature conversion twice, a multiplication, and polishing a sentence, 1 of them on the 5 shared questions |
| A search query contains Chinese, while the gather prompt requires English queries | 5 of 865 turns that call `search_news`, 3 of them in D11 | 9 of 632: 1 each in D4 and D12, 3 in D11, and 4 in the benchmark |
| Fidelity in details | Unsupported statements in entity update, event timeline, and period roundup questions: 19 and 25, with 8 and 4 on dates and 6 and 7 on attribution; about 9 outlets named in the body per answer | 17: 4 on dates, 4 on attribution, 8 misreadings, mistranslations, or numbers, and 1 title or role the reports do not give; 1.6 outlets named in the body per answer |

The fixes went through a regression. In the full behavior and benchmark runs of the intermediate version `4bc4351`, four issues appeared that the baseline did not have:

- Chinese questions answered in English: 5 of 153 direct replies in the behavior suite and 5 of 195 in the benchmark.
- Single-fact questions answered by the gather model itself after reading reports: 12 of 120 runs, which raised the false refusal rate to 5.8%.
- Asked for NVIDIA's market value and Jensen Huang's age in D10, the gather model did not search and replied that this is not something the news database answers: 4 of 5 runs.
- Asked to add a follow, the user gets the fixed reply for having no follows: 3 of 5 runs of C8.

The first three come from the same change. To make English questions get English replies, the gather prompt moved the Chinese examples scattered through its rules into a section of their own, removed the sentence in the output section about answering in the user's language, and added a section at the end requiring `reply_to_user` to use the language of the user's latest message. With only this change reverted on `4bc4351` and everything else unchanged, the three return to baseline levels, but direct replies to English questions go back to Chinese. The current version reverts the change, and code states the language of the current question next to it, as for synthesis.

The fourth comes from the fix to the follow check: after `check_follows`, a fixed reply that applies is sent directly instead of returning to the gather model, and the fixed reply for having no follows did not say where to add one. The current version states in the gather prompt that `check_follows` only reads the follow list and that a request to add or remove a follow gets a direct reply saying where to do it; the fixed reply for having no follows also says where to add them.

Results of the three versions on the same items, 3 runs per single-fact question and 5 runs each of A2, B2, C5, C9, F6, and C8; D10 has the 5 runs of the full run on `4bc4351` and 10 separate runs on each of the other two:

| Item | `4bc4351` | Change reverted only | Current | One-sided Fisher exact test p, `4bc4351` against current |
| --- | --- | --- | --- | --- |
| Single-fact questions not answered | 14 of 120 | 1 of 120 | 3 of 120 | 0.005 |
| Chinese questions in B2, C5, and F6 answered in English | 5 of 15 | 0 of 15 | 0 of 15 | 0.02 |
| D10 replying without searching | 4 of 5 | 1 of 10 | 1 of 10 | 0.017 |
| English questions in A2 and C9 answered in Chinese | 0 of 10 | 7 of 10 | 0 of 10 | None |
| C8 getting the fixed reply for having no follows | 3 of 5 | Not run | 0 of 5 | 0.08 |

Between the change reverted only and the current version, A2 and C9 answered in Chinese 7 of 10 against 0 of 10, p about 0.002: direct replies to English questions use English because of the language stated next to the question. Which of the adjustments in that change causes the three was not tested separately.

## Limitations

- The first snapshot's corpus spans about 10 days of English reports, and the numbers describe the system on this corpus. One benchmark version corresponds to one snapshot; after a snapshot change, numbers are compared only within the same version.
- Query embeddings and reranking come from Jina's hosted models, so retrieval results on the same snapshot may change when those models are updated. `deepseek-flash` is an alias, and the actual model is recorded in the turn records.
- The semantic-path-off configuration only simulates a missing query embedding, with reranking as usual. Embedding and reranking failing together is not tested.
- Fixed-query numbers describe retrieval given one reasonable query, and single-fact questions state the subject and the detail, so their queries hit easily. For the searches the gather model actually makes, see end-to-end retrieval recall.
- The difference between the original Chinese question configuration and the product configuration includes two things at once: the change of language, and the rewriting of the question into an entity name plus keywords. The two are not separated.
- Reports of one event are often split across several stories. Of the gold story groups of entity update and event timeline questions, 49 were reported by at least 2 publishers, and only 11 of them have all their publishers in one story: summaries of the same event from different outlets are often less similar than the linking threshold of 0.85, and for the 5 must-mention events outside the top 8 the similarity is between 0.56 and 0.84. Importance ranking sorts by a story's publisher count, so these events rank lower.
- The linking rule was not changed for this. Lowering the threshold alone merges different events of one storyline. Letting a model judge the candidates with a similarity between 0.70 and 0.85 was tried offline: on the 48 such gold story groups of entity updates and 7 of the event timeline questions, those with all publishers in one story rose from 11 to 34, but 2 pairs of different gold story groups were merged, and of 30 sampled merges only 17 were clearly the same event.
- Of the 10 event timeline questions, 5 come from different threads of the NVIDIA and Jensen Huang story. Only 1 question has 3 steps and the rest have 2: apart from this story, the snapshot has no event with reports at three stages. Story labels and must-mention events for entity updates were drafted by Claude and not confirmed by a human one by one; the gold labels of the other four categories were reviewed by a human.
- The off-topic citation rate follows whether a story names the entity. A story that never names it counts as off-topic even when it reports an event the gold lists; 21 of the 45 off-topic citations of the current version are of this kind.
- Resuming a run does not compare code versions, and `run.json` keeps the commit of the first start. Both benchmark baselines were resumed once, and the commit their second part ran on is not recorded; on the 22 and 20 questions with repetitions in both parts, the interval of the difference between the two parts contains 0 for every metric.
- Unanswerable questions have 20 per subtype, so subtypes resolve only large differences: when a subtype has no misanswer, the 95% upper bound of its misanswer rate is 16.8%. Narrative order in event timelines has no metric, and statements that get the order wrong are caught by the support check.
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
- When the registration of the previous turn's sources is broken, only the 6 scenarios of group H that rework the previous answer fail; the scenario that follows up on the content of the previous answer still passes, because the gather model searches again, at the cost of more tool calls and tokens.

## Commands

`python` in the commands is the interpreter of the `.venv` at the repository root, and the commands exit under any other interpreter. The packages of another environment may be older than `requirements.txt` requires; such a run still finishes without an error, but its results do not represent the product.

The commands that call language models are `run`, `judge`, `perturb` and `repeat` of `calibrate`, `external`, and `rgb`. `retrieval` calls no language model but calls Jina's embedding and rerank APIs. `validate`, `sheets`, `report`, and `compare` call no model.

`--only` takes IDs or ID prefixes separated by commas, quoted in PowerShell. `--name` resumes an existing run and exits when no run has that name. The run continues under the conditions it started with: the suite, snapshot database, `--reps`, and `--defect` for `run` and `retrieval`, and the dataset, its files, model, and effort for a run on a dataset. The command exits when these differ from `run.json`. A run started without `--name` is named after the minute it starts and exits when a run of that name exists; `--tag` tells runs started in the same minute apart.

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
