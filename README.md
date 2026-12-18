# ci-flake-triage

Pulls test results from GitHub Actions runs of my own repos, scores flaky tests, and sorts each
failure into product bug, environment, locator or data with a small LLM running locally in Ollama.
Reads JUnit XML and Playwright JSON reports from run artifacts and keeps everything in SQLite.

## Results so far

| Check | Result | Evidence |
|---|---|---|
| Live fetch from `rohi-mahajan6/payments-contract-tests-pact` | 9 runs, 27 artifacts, 45 report files, 405 results (383 passed, 22 failed), 0 artifacts expired | `fetch` output on 2026-12-18; counts confirmed with a read-only query on the SQLite file |
| Flake score on that data | No score. Each of the 9 runs is on a different commit, so no test ran twice on the same commit | `score` output and query: at most 1 execution per test per commit |
| Pact consumer version removed from test names | 0 of 405 stored test ids contain a consumer version | Read-only query |
| Classification with `qwen2.5:3b` | Same 5 failures, current prompt: category right 5/5 (all `product_bug`), reasons verified 4/5 | `classify --limit 5` output and a read-only query of the `classifications` table |
| Unit tests | 89 pass on Python 3.12.16 in a container with no network | `pytest` |
| CI run | TODO: no GitHub repo or workflow yet | |

All 22 failures come from two branches that break the Pact contract on purpose, so every one is a
real product bug. That makes `product_bug` the right answer for all 5 classified failures, and this
sample does not measure accuracy across categories. It only shows the model can say `product_bug` for
contract breaks.

With the first prompt the model labeled 4 of the 5 as `product_bug`. It labeled
`rejectsInvalidAmountOrCurrencyWith422 ... amount 0` as `data`, with the `data` definition from the
prompt copied word for word as its reason. Its message was "Expected: amount must be greater than 0,
Actual: value must not be null": the field had been renamed in the API, so this is a product change.
The current prompt says an error or validation message from the application under test is a product
bug, asks the reason to quote the failure message, and gives one example. With it, all 5 are
`product_bug`. 4 reasons quote their failure message. The fifth, for
`sameOrderWithDifferentAmountOrCurrencyReturns409WithExistingPaymentId ... 10.00 EUR`, is
'The API rejected the request: "currency must not be blank"', copied from the prompt's example. Its
real message is "Expected status code <201> but was <422>". The reason check stores it as unverified.

All 405 fetched results are JUnit XML. The Playwright parser is tested only on a fixture file so far.

## Run it

Needs Docker and a fine-grained GitHub token in `GH_TOKEN` (read-only: Actions and Metadata on the
repos you fetch). From the repo root, in PowerShell:

```powershell
docker run --rm -e GH_TOKEN -v "${PWD}:/app" -w /app python:3.12.16-slim sh -c "pip install -q -r requirements.txt && python -m flake_triage fetch --repo OWNER/NAME && python -m flake_triage score"
```

Results go to `data/flake-triage.db`. To classify stored failures, install Ollama, run
`ollama pull qwen2.5:3b`, then run the same container with `-e OLLAMA_URL=http://host.docker.internal:11434`
and `python -m flake_triage classify --limit 5`.

Tests: `pip install -r requirements-dev.txt` and `python -m pytest`.

## Architecture

```mermaid
flowchart LR
    gh[(GitHub Actions<br/>runs + artifacts)] -->|REST API, GH_TOKEN| fetch[fetch]
    fetch --> parse[parse<br/>JUnit XML, Playwright JSON]
    parse --> sqlite[(SQLite<br/>runs, test_results,<br/>classifications)]
    sqlite --> score[score<br/>reruns of the same commit]
    sqlite -->|failed and errored results| classify[classify]
    classify <-->|prompt / JSON reply| ollama[Ollama<br/>qwen2.5:3b, local]
    classify -->|category + reason| sqlite
    score -.-> dash[dashboard<br/>GitHub Pages, later]
    sqlite -.-> dash
```

## Design decisions

**The flake score only counts reruns of the same commit.** Results are grouped by repo, test and
commit SHA. A group with 2 or more executions is a rerun group. If it has at least one pass and one
failure, the same code gave different results, and those failures count as flaky. A commit where every
rerun failed is a consistent failure, more likely a real bug, so it is not counted as a flake.
Score = failures in mixed groups / executions in all rerun groups. A test that ran once per commit
gets no score. Failures across different commits say nothing about flakiness, because the code changed.

**Only the latest attempt of each run is read.** The artifacts API lists a run's artifacts without
saying which attempt uploaded them, so results cannot be tied to an earlier attempt. Separate runs
on the same commit (a manual dispatch, a second push of the same SHA) and Playwright retries inside one
run do count as reruns. A "Re-run jobs" in the GitHub UI replaces the earlier attempt in this data.

**The Pact consumer version is dropped from test names.** Pact JVM names each provider verification
after the consumer version it checked, for example
`Pact between checkout-service (<sha>) and payments-service - <interaction>`. The SHA changes on every
commit, which would give the same interaction a new test id each time. The parser removes the
version so ids stay stable. Other names are left as they are.

**`fetch --refetch` replaces a run's results.** It deletes the run's stored results and loads them
again, so running it twice never creates duplicates. Classifications of those results are deleted
with them and have to be run again.

**A reason that does not quote the failure message is stored as unverified.** After the model
answers, the code checks that the text the reason quotes appears in the failure message, ignoring
case, quote characters and line breaks. Quotes shorter than 8 characters do not count. If the check
fails, the category is kept and the reason is stored with `reason_verified = 0`, next to the raw model
output. A small model can copy text from the prompt instead of the message; this keeps that visible
instead of showing an invented reason as fact.

**The classifier sits behind a one-method interface.** `Model.complete(prompt) -> str` is all the
classification code calls, so tests use a fake model and a fake HTTP transport. The Ollama request asks
for JSON that matches a schema with the four categories, at temperature 0. A reply without valid JSON
or a known category is stored as `unclassified` with the raw text, so bad output is visible and
nothing is guessed.

## Test inventory

From `pytest` on Python 3.12.16 (89 passed, no network):

| File | Tests | Covers |
|---|---:|---|
| `tests/test_junit_parser.py` | 16 | Surefire and pytest reports, nested suites, outcomes, messages, Pact version removal |
| `tests/test_playwright_parser.py` | 7 | One row per retry, test ids with project name, status mapping, durations |
| `tests/test_score.py` | 10 | Flake score rules on synthetic data |
| `tests/test_github_fetch.py` | 12 | Paging, artifact zips, expired artifacts, refetch, rate limit, token not sent to blob storage |
| `tests/test_classify.py` | 40 | Prompt, reply parsing, reason check, stored classifications, schema upgrade, Ollama request body and errors |
| `tests/test_cli.py` | 4 | `score` output, `fetch` without a token, database path from the environment |

## What I'd add next

- A labeled set of real failures from all four categories to measure the classifier, and a second
  prompt example (a `data` failure) so the model is not shown only one answer to copy.
- The CI workflow with a weekly cron that fetches and scores my repos, and a GitHub Pages dashboard.
- Results from a Playwright repo, to test that parser on real reports.
- Per-attempt results, by having the source workflows put `run_attempt` in artifact names.

## License — MIT. See LICENSE.
