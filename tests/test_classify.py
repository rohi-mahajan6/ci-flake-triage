"""Classifier tests with a fake model and a fake Ollama HTTP transport. No network."""

import json

import httpx
import pytest

from flake_triage import db
from flake_triage.__main__ import main
from flake_triage.classify import (
    CATEGORIES,
    UNCLASSIFIED,
    ClassifierError,
    Failure,
    OllamaModel,
    build_prompt,
    classify,
    classify_stored_failures,
    parse_response,
    verify_reason,
)
from flake_triage.models import TestResult


class FakeModel:
    """Returns canned replies in order and records the prompts it was sent."""

    def __init__(self, *replies, name="fake-model"):
        self.name = name
        self.replies = list(replies)
        self.prompts = []

    def complete(self, prompt):
        self.prompts.append(prompt)
        return self.replies.pop(0)

    def close(self):
        pass


def reply(category, reason="because"):
    return json.dumps({"category": category, "reason": reason})


LOCATOR_FAILURE = Failure(
    test_id="checkout.spec.ts::payment > pays with a saved card [chromium]",
    kind="playwright",
    message="locator.click: Timeout 30000ms exceeded.\nwaiting for getByRole('button', { name: 'Pay' })",
)


# --- prompt -----------------------------------------------------------------------

def test_prompt_names_every_category_and_includes_the_failure():
    prompt = build_prompt(LOCATOR_FAILURE)

    for category in CATEGORIES:
        assert category in prompt
    assert LOCATOR_FAILURE.test_id in prompt
    assert "getByRole('button', { name: 'Pay' })" in prompt
    assert "Report type: playwright" in prompt


def test_prompt_requires_the_reason_to_quote_the_failure_message():
    prompt = build_prompt(LOCATOR_FAILURE)

    assert "The reason must quote the part of the failure message that decided the category" in prompt
    assert '"reason": "<one short sentence that quotes the failure message>"' in prompt


def test_prompt_says_application_validation_errors_are_product_bugs_not_data():
    prompt = build_prompt(LOCATOR_FAILURE)

    assert ("An error or validation message produced by the application under test is product_bug, not\n"
            "  data.") in prompt
    assert "data: only for problems with the test's own data, state or setup" in prompt


def test_prompt_example_answer_is_valid_json_with_a_quoted_reason():
    prompt = build_prompt(LOCATOR_FAILURE)
    example = next(line for line in prompt.splitlines() if line.startswith("Answer: {"))

    answer = json.loads(example.removeprefix("Answer: "))

    assert answer == {"category": "product_bug",
                      "reason": 'The API rejected the request: "currency must not be blank".'}


def test_prompt_truncates_long_messages():
    prompt = build_prompt(Failure("t", "junit", "x" * 10_000))

    assert "x" * 1500 + " [truncated]" in prompt
    assert "x" * 1501 not in prompt


def test_prompt_says_when_the_report_had_no_message():
    assert "(no message in the report)" in build_prompt(Failure("t", "junit", ""))


# --- parsing model output -------------------------------------------------------------

@pytest.mark.parametrize("category", CATEGORIES)
def test_reads_each_known_category(category):
    result = parse_response(reply(category, "short reason"))

    assert (result.category, result.reason) == (category, "short reason")


def test_reads_json_inside_code_fences_and_extra_text():
    text = 'Here you go:\n```json\n{"category": "environment", "reason": "connection refused"}\n```'

    assert parse_response(text).category == "environment"


def test_normalizes_case_and_spaces_in_the_category():
    assert parse_response('{"category": "Product Bug", "reason": "r"}').category == "product_bug"


@pytest.mark.parametrize("text, why", [
    ('{"category": "flaky", "reason": "r"}', "unknown category 'flaky'"),
    ('{"reason": "no category"}', "unknown category None"),
    ("I think it is a locator problem.", "model output had no JSON object"),
    ('{"category": "data", "reason": }', "model output was not valid JSON"),
    ("", "model output had no JSON object"),
])
def test_anything_else_is_unclassified_and_keeps_the_raw_text(text, why):
    result = parse_response(text)

    assert result.category == UNCLASSIFIED
    assert result.reason == why
    assert result.raw == text


def test_classify_sends_the_prompt_to_the_model_and_parses_the_reply():
    model = FakeModel(reply("locator", "button not found"))

    result = classify(model, LOCATOR_FAILURE)

    assert result.category == "locator"
    assert model.prompts == [build_prompt(LOCATOR_FAILURE)]


# --- reason check -----------------------------------------------------------------------

PACT_MESSAGE = ("Failures:\n\n1) Verifying a pact between checkout-service and payments-service - "
                "a request for payment 123: has status code 200\n\n    1.1) status: expected status of 200 but was 500")
REST_ASSURED_MESSAGE = "1 expectation failed.\nExpected status code <201> but was <422>."


def test_reason_that_quotes_the_failure_message_is_verified():
    assert verify_reason("Expected status of 200 but was 500.", PACT_MESSAGE)
    assert verify_reason('The API answered with "Expected status code <201> but was <422>".', REST_ASSURED_MESSAGE)


def test_reason_copied_from_the_prompt_example_is_unverified():
    # what qwen2.5:3b answered for result 243; its message says nothing about currency
    assert not verify_reason('The API rejected the request: "currency must not be blank".', REST_ASSURED_MESSAGE)


@pytest.mark.parametrize("reason", ["", "   ", '""'])
def test_empty_reason_is_unverified(reason):
    assert not verify_reason(reason, REST_ASSURED_MESSAGE)


def test_matching_ignores_case_quote_characters_and_line_breaks():
    message = "locator.click: Timeout 30000ms exceeded.\nwaiting for getByRole('button', { name: 'Pay' })"

    assert verify_reason('"TIMEOUT 30000MS EXCEEDED. waiting for getByRole(button"', message)


def test_every_quoted_part_must_be_in_the_message():
    assert verify_reason('"Expected status code <201>" and "but was <422>"', REST_ASSURED_MESSAGE)
    assert not verify_reason('"Expected status code <201>" and "currency must not be blank"', REST_ASSURED_MESSAGE)


def test_a_very_short_quote_does_not_count():
    assert not verify_reason('"422"', REST_ASSURED_MESSAGE)


def test_classify_marks_the_reason_verified_or_not_and_keeps_the_category():
    quoting = classify(FakeModel(reply("product_bug", "Expected status code <201> but was <422>.")),
                       Failure("t", "junit", REST_ASSURED_MESSAGE))
    copied = classify(FakeModel(reply("product_bug", 'The API rejected the request: "currency must not be blank".')),
                      Failure("t", "junit", REST_ASSURED_MESSAGE))

    assert (quoting.category, quoting.reason_verified) == ("product_bug", True)
    assert (copied.category, copied.reason_verified) == ("product_bug", False)
    assert copied.reason == 'The API rejected the request: "currency must not be blank".'
    assert "currency must not be blank" in copied.raw


def test_unclassified_reply_is_never_verified():
    result = classify(FakeModel("Expected status code <201> but was <422>."), Failure("t", "junit", REST_ASSURED_MESSAGE))

    assert (result.category, result.reason_verified) == (UNCLASSIFIED, False)


# --- stored failures ------------------------------------------------------------------

@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    results = [
        ("reports", "r.xml", "junit", TestResult("c::passes", "s", "passes", "passed")),
        ("reports", "r.xml", "junit", TestResult("c::fails", "s", "fails", "failed", message="expected 201 but was 500")),
        ("reports", "r.xml", "junit", TestResult("c::errors", "s", "errors", "error", message="Connection refused")),
        ("reports", "r.xml", "junit", TestResult("c::skipped", "s", "skipped", "skipped")),
    ]
    db.save_run(connection, "owner/app", {"id": 1, "run_attempt": 1, "head_sha": "sha1"}, results)
    yield connection
    connection.close()


def stored(conn):
    return [tuple(r) for r in conn.execute(
        """SELECT t.test_id, c.model, c.category, c.reason FROM classifications c
           JOIN test_results t ON t.id = c.result_id ORDER BY t.id""")]


def test_classifies_only_failed_and_errored_results(conn):
    model = FakeModel(reply("product_bug", "500 from the api"), reply("environment", "connection refused"))

    done = classify_stored_failures(conn, model)

    assert len(done) == 2
    assert stored(conn) == [
        ("c::fails", "fake-model", "product_bug", "500 from the api"),
        ("c::errors", "fake-model", "environment", "connection refused"),
    ]


def test_does_not_classify_the_same_failure_twice_with_the_same_model(conn):
    classify_stored_failures(conn, FakeModel(reply("product_bug"), reply("environment")))

    assert classify_stored_failures(conn, FakeModel()) == []  # FakeModel() would fail if called


def test_another_model_classifies_the_same_failures_again(conn):
    classify_stored_failures(conn, FakeModel(reply("product_bug"), reply("environment"), name="a"))
    classify_stored_failures(conn, FakeModel(reply("data"), reply("data"), name="b"))

    assert [(m, c) for _, m, c, _ in stored(conn)] == [
        ("a", "product_bug"), ("b", "data"), ("a", "environment"), ("b", "data")]


def test_limit_caps_how_many_failures_are_sent(conn):
    model = FakeModel(reply("product_bug"))

    classify_stored_failures(conn, model, limit=1)

    assert len(model.prompts) == 1


def test_stores_the_verified_flag_with_each_classification(conn):
    classify_stored_failures(conn, FakeModel(
        reply("product_bug", '"expected 201 but was 500"'),
        reply("environment", '"Connection timed out"')))

    rows = conn.execute("SELECT category, reason_verified FROM classifications ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("product_bug", 1), ("environment", 0)]


def test_older_database_gets_the_reason_verified_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE classifications (id INTEGER PRIMARY KEY, result_id INTEGER NOT NULL,
                   model TEXT NOT NULL, category TEXT NOT NULL, reason TEXT, raw_response TEXT,
                   classified_at TEXT NOT NULL, UNIQUE (result_id, model))""")
    old.execute("INSERT INTO classifications (result_id, model, category, classified_at) VALUES (1, 'm', 'data', 't')")
    old.commit()
    old.close()

    conn = db.connect(str(path))

    assert conn.execute("SELECT reason_verified FROM classifications").fetchone()[0] == 0
    conn.close()


def test_unclassified_replies_are_stored_with_the_raw_output(conn):
    classify_stored_failures(conn, FakeModel("no idea", reply("environment")))

    raw = conn.execute("SELECT category, raw_response FROM classifications ORDER BY id").fetchall()
    assert [tuple(r) for r in raw][0] == (UNCLASSIFIED, "no idea")


# --- Ollama client against a fake transport --------------------------------------------------

def test_ollama_request_asks_for_structured_json_at_temperature_0():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"model": "qwen2.5:3b", "response": reply("locator"), "done": True})

    model = OllamaModel("qwen2.5:3b", transport=httpx.MockTransport(handler))

    assert model.complete("the prompt") == reply("locator")
    body = json.loads(sent[0].content)
    assert sent[0].url.path == "/api/generate"
    assert body["model"] == "qwen2.5:3b"
    assert body["prompt"] == "the prompt"
    assert body["stream"] is False
    assert body["options"] == {"temperature": 0}
    assert body["format"]["properties"]["category"]["enum"] == list(CATEGORIES)


def test_ollama_not_running_is_a_clear_error():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    model = OllamaModel(transport=httpx.MockTransport(refuse))

    with pytest.raises(ClassifierError, match="cannot reach Ollama at http://localhost:11434"):
        model.complete("p")


def test_missing_model_says_which_model_to_pull():
    model = OllamaModel("qwen2.5:3b", transport=httpx.MockTransport(
        lambda r: httpx.Response(404, json={"error": "model 'qwen2.5:3b' not found"})))

    with pytest.raises(ClassifierError, match=r"ollama pull qwen2.5:3b"):
        model.complete("p")


# --- CLI -----------------------------------------------------------------------------

def test_classify_command_prints_counts_per_category(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "f.db")
    conn = db.connect(path)
    db.save_run(conn, "owner/app", {"id": 1, "run_attempt": 1, "head_sha": "s"},
                [("r", "r.xml", "junit", TestResult("c::a", "s", "a", "failed")),
                 ("r", "r.xml", "junit", TestResult("c::b", "s", "b", "failed"))])
    conn.close()
    monkeypatch.setattr("flake_triage.__main__.make_model",
                        lambda args: FakeModel(reply("data"), reply("data"), name=args.model))

    assert main(["--db", path, "classify"]) == 0
    assert capsys.readouterr().out.strip() == "classified 2 failures with qwen2.5:3b: data 2; reasons verified 0/2"


def test_classify_command_exits_1_when_ollama_is_unreachable(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "f.db")
    conn = db.connect(path)
    db.save_run(conn, "owner/app", {"id": 1, "run_attempt": 1, "head_sha": "s"},
                [("r", "r.xml", "junit", TestResult("c::a", "s", "a", "failed"))])
    conn.close()

    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr("flake_triage.__main__.make_model",
                        lambda args: OllamaModel(args.model, transport=httpx.MockTransport(refuse)))

    assert main(["--db", path, "classify"]) == 1
    assert "cannot reach Ollama" in capsys.readouterr().err
