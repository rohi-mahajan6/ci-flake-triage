import json

import pytest

from flake_triage.models import FAILED, PASSED, SKIPPED
from flake_triage.parsers import ReportFormatError, parse_playwright_json, parse_report


@pytest.fixture
def results(fixture_bytes):
    return parse_playwright_json(fixture_bytes("playwright-report.json"))


def test_returns_one_result_per_attempt(results):
    assert len(results) == 6


def test_builds_test_id_from_file_describe_title_and_project(results):
    ids = sorted({r.test_id for r in results})

    assert ids == [
        "checkout.spec.ts::guest can open the cart [chromium]",
        "checkout.spec.ts::payment > pays with a saved card [chromium]",
        "checkout.spec.ts::payment > pays with a saved card [firefox]",
        "checkout.spec.ts::payment > shows the refund policy [chromium]",
    ]


def test_keeps_retry_number_and_outcome_of_each_attempt(results):
    flaky = [r for r in results if r.test_id.endswith("pays with a saved card [chromium]")]

    assert [(r.retry, r.outcome) for r in flaky] == [(0, FAILED), (1, PASSED)]
    assert flaky[0].message.startswith("locator.click: Timeout 30000ms exceeded.")


def test_maps_timed_out_to_failed_and_skipped_to_skipped(results):
    firefox = [r for r in results if r.test_id.endswith("[firefox]")]
    skipped = [r for r in results if "refund policy" in r.test_id]

    assert [r.outcome for r in firefox] == [FAILED, FAILED]
    assert [r.outcome for r in skipped] == [SKIPPED]


def test_converts_duration_from_milliseconds_to_seconds(results):
    first = next(r for r in results if "open the cart" in r.test_id)

    assert first.duration_s == pytest.approx(1.52)
    assert first.suite == "checkout.spec.ts"
    assert first.name == "guest can open the cart"


def test_rejects_json_that_is_not_a_playwright_report():
    with pytest.raises(ReportFormatError):
        parse_playwright_json(json.dumps({"name": "package", "version": "1.0.0"}))
    with pytest.raises(ReportFormatError):
        parse_playwright_json("{not json")


def test_parse_report_ignores_other_json_files(fixture_bytes):
    assert parse_report("package.json", b'{"name": "x"}') == (None, [])
    kind, results = parse_report("playwright-report/results.json", fixture_bytes("playwright-report.json"))
    assert kind == "playwright"
    assert len(results) == 6
