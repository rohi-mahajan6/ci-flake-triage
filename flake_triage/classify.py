"""Sort a test failure into product_bug / environment / locator / data with a local LLM.

The model sits behind the Model interface (one method: complete(prompt) -> str), so the
logic here can be tested with a fake. OllamaModel is the real implementation; it talks
to a local Ollama server and sends nothing anywhere else.
"""

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

import httpx

CATEGORIES = ("product_bug", "environment", "locator", "data")
UNCLASSIFIED = "unclassified"
DEFAULT_MODEL = "qwen2.5:3b"
DEFAULT_OLLAMA_URL = "http://localhost:11434"
PROMPT_MESSAGE_LIMIT = 1500
# a quote shorter than this proves nothing ("expected", "500")
MIN_QUOTE_CHARS = 8
QUOTE_CHARS = "\"'`"

PROMPT = """You sort failed automated tests by cause. Pick exactly one category.

product_bug: the application under test behaved wrong. The test reached the code and an
  assertion on its result failed: wrong status code, wrong value, missing field, wrong state.
environment: the test could not run properly because of infrastructure: connection refused,
  DNS or network errors, a container or service that did not start, CI runner or browser
  crashes, out of memory, network timeouts.
locator: a UI element could not be found or used: selector or locator timeout, element not
  found, not visible, detached, strict mode violation with several matches.
data: only for problems with the test's own data, state or setup: missing seed data, a fixture
  problem, a duplicate record created by an earlier test, an expired test account, a provider
  state that was not set up.

Rules:
- An error or validation message produced by the application under test is product_bug, not
  data. The application answered; its answer was not what the test expected.
- The reason must quote the part of the failure message that decided the category, in double quotes.

Example:
Failure message: Expected status code <201> but was <422>. Actual detail: currency must not be blank
Answer: {{"category": "product_bug", "reason": "The API rejected the request: \\"currency must not be blank\\"."}}

Answer with JSON only: {{"category": "<one of: {categories}>", "reason": "<one short sentence that quotes the failure message>"}}

Test: {test_id}
Report type: {kind}
Failure message:
{message}
"""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "reason": {"type": "string"},
    },
    "required": ["category", "reason"],
}


class ClassifierError(RuntimeError):
    pass


class Model(Protocol):
    name: str

    def complete(self, prompt: str) -> str: ...


@dataclass(frozen=True)
class Failure:
    test_id: str
    kind: str
    message: str


@dataclass(frozen=True)
class Classification:
    category: str
    reason: str
    raw: str
    reason_verified: bool = False


def _normalize(text):
    for ch in QUOTE_CHARS:
        text = text.replace(ch, "")
    return " ".join(text.lower().split())


def verify_reason(reason, message):
    """True when the text the reason quotes appears in the failure message.

    Text inside double quotes in the reason is what it quotes; every quoted part must be
    found. With no double quotes, the whole reason must be found. Matching ignores case,
    quote characters, runs of whitespace and a trailing period."""
    quoted = re.findall(r'"([^"]+)"', reason or "")
    candidates = quoted or [reason or ""]
    target = _normalize(message or "")
    for candidate in candidates:
        text = _normalize(candidate).rstrip(".").strip()
        if len(text) < MIN_QUOTE_CHARS or text not in target:
            return False
    return True


def build_prompt(failure):
    message = (failure.message or "(no message in the report)").strip()
    if len(message) > PROMPT_MESSAGE_LIMIT:
        message = message[:PROMPT_MESSAGE_LIMIT] + " [truncated]"
    return PROMPT.format(categories=", ".join(CATEGORIES), test_id=failure.test_id,
                         kind=failure.kind, message=message)


def parse_response(text):
    """Read {"category", "reason"} from model output. Anything that is not valid JSON with
    a known category becomes 'unclassified'; the raw text is kept either way."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)  # tolerate ``` fences or text around it
    if not match:
        return Classification(UNCLASSIFIED, "model output had no JSON object", text or "")
    try:
        body = json.loads(match.group(0))
    except json.JSONDecodeError:
        return Classification(UNCLASSIFIED, "model output was not valid JSON", text)
    category = str(body.get("category", "")).strip().lower().replace(" ", "_")
    if category not in CATEGORIES:
        return Classification(UNCLASSIFIED, f"unknown category {body.get('category')!r}", text)
    return Classification(category, str(body.get("reason", "")).strip(), text)


def classify(model, failure):
    """Ask the model, then check that its reason quotes the failure message. A reason that
    does not is kept with reason_verified False; the category is kept either way."""
    result = parse_response(model.complete(build_prompt(failure)))
    if result.category == UNCLASSIFIED:
        return result
    return replace(result, reason_verified=verify_reason(result.reason, failure.message))


def classify_stored_failures(conn, model, repo=None, limit=50):
    """Classify failed and errored results that have no classification from this model yet.
    Returns the list of (result id, Classification) it stored."""
    sql = """SELECT t.id, t.test_id, t.report_kind, t.message
             FROM test_results t
             WHERE t.outcome IN ('failed', 'error')
               AND NOT EXISTS (SELECT 1 FROM classifications c
                               WHERE c.result_id = t.id AND c.model = ?)"""
    params = [model.name]
    if repo:
        sql += " AND t.repo = ?"
        params.append(repo)
    sql += " ORDER BY t.id LIMIT ?"
    params.append(limit)

    done = []
    for row in conn.execute(sql, params).fetchall():
        result = classify(model, Failure(row["test_id"], row["report_kind"], row["message"] or ""))
        with conn:
            conn.execute(
                """INSERT INTO classifications
                   (result_id, model, category, reason, reason_verified, raw_response, classified_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (row["id"], model.name, result.category, result.reason, int(result.reason_verified),
                 result.raw, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        done.append((row["id"], result))
    return done


class OllamaModel:
    """Calls POST /api/generate on a local Ollama server.

    Not run against a real Ollama server yet; tests use a fake HTTP transport."""

    def __init__(self, name=DEFAULT_MODEL, base_url=DEFAULT_OLLAMA_URL, transport=None, timeout=120.0):
        self.name = name
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=timeout)

    def complete(self, prompt):
        payload = {
            "model": self.name,
            "prompt": prompt,
            "stream": False,
            "format": RESPONSE_SCHEMA,  # structured output: Ollama constrains the reply to this schema
            "options": {"temperature": 0},
        }
        try:
            response = self._http.post("/api/generate", json=payload)
        except httpx.TransportError as e:
            raise ClassifierError(
                f"cannot reach Ollama at {self.base_url} ({e}). Is it installed and running?") from e
        if response.status_code == 404:
            raise ClassifierError(f"Ollama has no model {self.name!r}. Run: ollama pull {self.name}")
        if response.status_code >= 400:
            raise ClassifierError(f"Ollama returned {response.status_code}: {response.text[:300]}")
        return response.json().get("response", "")

    def close(self):
        self._http.close()
