"""Parsers for JUnit XML (surefire, failsafe, pytest) and Playwright JSON reports."""

import json
import re
import xml.etree.ElementTree as ET

from .models import ERROR, FAILED, PASSED, SKIPPED, TestResult

MESSAGE_LIMIT = 2000

# Pact JVM names each provider verification after the consumer version it verified:
#   "Pact between checkout-service (bc517d6...) and payments-service - <interaction>"
# The version changes on every commit, so it is dropped to keep the test id stable.
PACT_CONSUMER_VERSION = re.compile(r"(Pact between \S+) \([^)]*\)( and )")


class ReportFormatError(ValueError):
    pass


def _clip(text):
    text = (text or "").strip()
    return text if len(text) <= MESSAGE_LIMIT else text[:MESSAGE_LIMIT] + " [truncated]"


def normalize_test_name(name):
    return PACT_CONSUMER_VERSION.sub(r"\1\2", name)


def _seconds(value):
    try:
        return float(value) if value not in (None, "") else 0.0
    except ValueError:
        return 0.0


# --- JUnit XML ---------------------------------------------------------------

def parse_junit_xml(data):
    """Parse JUnit XML bytes or text. The root can be <testsuites> or <testsuite>;
    suites can be nested."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ReportFormatError(f"not valid XML: {e}") from e
    if root.tag not in ("testsuites", "testsuite"):
        raise ReportFormatError(f"not a JUnit report: root element is <{root.tag}>")

    results = []
    suites = [root] if root.tag == "testsuite" else []
    suites += [s for s in root.iter("testsuite") if s is not root]
    for suite in suites:
        suite_name = suite.get("name", "")
        # only direct children: nested suites are visited on their own
        for case in suite.findall("testcase"):
            results.append(_junit_case(case, suite_name))
    return results


def _junit_case(case, suite_name):
    name = normalize_test_name(case.get("name", ""))
    classname = case.get("classname") or suite_name
    failure = case.find("failure")
    error = case.find("error")
    skipped = case.find("skipped")
    if failure is not None:
        outcome, detail = FAILED, failure
    elif error is not None:
        outcome, detail = ERROR, error
    elif skipped is not None:
        outcome, detail = SKIPPED, skipped
    else:
        outcome, detail = PASSED, None

    message = ""
    if detail is not None:
        message = detail.get("message") or detail.text or ""
    return TestResult(
        test_id=f"{classname}::{name}",
        suite=suite_name,
        name=name,
        outcome=outcome,
        duration_s=_seconds(case.get("time")),
        message=_clip(message),
    )


# --- Playwright JSON -----------------------------------------------------------

_PLAYWRIGHT_STATUS = {
    "passed": PASSED,
    "failed": FAILED,
    "timedOut": FAILED,
    "interrupted": FAILED,
    "skipped": SKIPPED,
}


def parse_playwright_json(data):
    """Parse a Playwright JSON report (reporter: 'json'). Every attempt of a test is
    returned as its own result, with retry = attempt number inside that run."""
    try:
        report = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ReportFormatError(f"not valid JSON: {e}") from e
    if not is_playwright_report(report):
        raise ReportFormatError("not a Playwright JSON report: no top-level 'suites' and 'config'")

    results = []
    for suite in report["suites"]:
        _walk_suite(suite, [], results)
    return results


def is_playwright_report(report):
    return isinstance(report, dict) and isinstance(report.get("suites"), list) and "config" in report


def _walk_suite(suite, titles, results):
    file = suite.get("file", "")
    # the top-level suite title is the file name; keep only describe() titles in the path
    title = suite.get("title", "")
    path = titles if title == file else titles + [title]
    for spec in suite.get("specs", []):
        spec_path = path + [spec.get("title", "")]
        spec_file = spec.get("file") or file
        for test in spec.get("tests", []):
            project = test.get("projectName", "")
            test_id = f"{spec_file}::{' > '.join(t for t in spec_path if t)}"
            if project:
                test_id += f" [{project}]"
            for attempt in test.get("results", []):
                results.append(_playwright_result(attempt, test_id, spec_file, spec_path[-1]))
    for child in suite.get("suites", []):
        _walk_suite(child, path, results)


def _playwright_result(attempt, test_id, file, name):
    status = attempt.get("status", "")
    outcome = _PLAYWRIGHT_STATUS.get(status, FAILED)
    error = attempt.get("error") or {}
    message = error.get("message", "") if isinstance(error, dict) else str(error)
    return TestResult(
        test_id=test_id,
        suite=file,
        name=name,
        outcome=outcome,
        duration_s=_seconds(attempt.get("duration", 0)) / 1000.0,
        message=_clip(message),
        retry=int(attempt.get("retry", 0) or 0),
    )


# --- detection -----------------------------------------------------------------

def parse_report(filename, data):
    """Parse a file from an artifact if it is a report we know. Returns (kind, results)
    or (None, []) for anything else."""
    lower = filename.lower()
    if lower.endswith(".xml"):
        try:
            return "junit", parse_junit_xml(data)
        except ReportFormatError:
            return None, []
    if lower.endswith(".json"):
        try:
            return "playwright", parse_playwright_json(data)
        except ReportFormatError:
            return None, []
    return None, []
