import pytest

from flake_triage.models import ERROR, FAILED, PASSED, SKIPPED
from flake_triage.parsers import ReportFormatError, parse_junit_xml, parse_report


def by_name(results):
    return {r.name: r for r in results}


def test_reads_every_outcome_from_a_surefire_report(fixture_bytes):
    results = by_name(parse_junit_xml(fixture_bytes("surefire-report.xml")))

    assert {n: r.outcome for n, r in results.items()} == {
        "readsPaymentById": PASSED,
        "mapsUnprocessableEntityToRejected": FAILED,
        "wrapsConnectionFailure": ERROR,
        "retriesOnTimeout": SKIPPED,
    }


def test_builds_test_id_from_classname_and_name(fixture_bytes):
    result = by_name(parse_junit_xml(fixture_bytes("surefire-report.xml")))["readsPaymentById"]

    assert result.test_id == "com.example.payments.PaymentsClientTest::readsPaymentById"
    assert result.suite == "com.example.payments.PaymentsClientTest"
    assert result.duration_s == pytest.approx(0.120)
    assert result.retry == 0


def test_keeps_failure_message_and_falls_back_to_body_text(fixture_bytes):
    results = by_name(parse_junit_xml(fixture_bytes("surefire-report.xml")))

    assert results["mapsUnprocessableEntityToRejected"].message == "expected: <422> but was: <500>"
    assert results["wrapsConnectionFailure"].message == "Connection refused"
    assert results["readsPaymentById"].message == ""


def test_reads_a_pytest_report_with_a_testsuites_root(fixture_bytes):
    results = parse_junit_xml(fixture_bytes("pytest-report.xml"))

    assert [(r.test_id, r.outcome) for r in results] == [
        ("tests.test_orders::test_creates_order", PASSED),
        ("tests.test_orders::test_rejects_empty_cart[guest]", PASSED),
        ("tests.test_orders::test_rejects_empty_cart[member]", FAILED),
    ]
    assert results[2].message == "AssertionError: assert 200 == 400"


def test_reads_nested_suites_once_each():
    xml = """<testsuites>
      <testsuite name="outer">
        <testcase classname="a.Outer" name="one"/>
        <testsuite name="inner">
          <testcase classname="a.Inner" name="two"><failure message="boom"/></testcase>
        </testsuite>
      </testsuite>
    </testsuites>"""

    results = parse_junit_xml(xml)

    assert [(r.test_id, r.outcome) for r in results] == [("a.Outer::one", PASSED), ("a.Inner::two", FAILED)]


def test_uses_suite_name_when_classname_is_missing():
    results = parse_junit_xml('<testsuite name="smoke"><testcase name="loads home page"/></testsuite>')

    assert results[0].test_id == "smoke::loads home page"


def test_truncates_very_long_messages():
    long = "x" * 5000
    results = parse_junit_xml(f'<testsuite name="s"><testcase name="t"><failure message="{long}"/></testcase></testsuite>')

    assert len(results[0].message) < 2100
    assert results[0].message.endswith("[truncated]")


@pytest.mark.parametrize("data", ["<html><body/></html>", "not xml at all", ""])
def test_rejects_input_that_is_not_a_junit_report(data):
    with pytest.raises(ReportFormatError):
        parse_junit_xml(data)


def test_parse_report_skips_unknown_files_instead_of_failing(fixture_bytes):
    assert parse_report("pom.xml", b"<project/>") == (None, [])
    assert parse_report("notes.txt", b"hello") == (None, [])
    kind, results = parse_report("target/surefire-reports/TEST-x.xml", fixture_bytes("surefire-report.xml"))
    assert kind == "junit"
    assert len(results) == 4


def pact_case(version, interaction):
    name = (f"verifyInteraction(PactVerificationContext) Pact between checkout-service ({version}) "
            f"and payments-service - {interaction}")
    return f'<testcase classname="com.example.payments.contract.PaymentsProviderPactTest" name="{name}"/>'


def test_drops_the_pact_consumer_version_from_provider_verification_names():
    xml = f'<testsuite name="s">{pact_case("bc517d6dfc8463f931b4bd521eae2872e25ece97", "a request for payment 123")}</testsuite>'

    [result] = parse_junit_xml(xml)

    assert result.name == ("verifyInteraction(PactVerificationContext) Pact between checkout-service "
                           "and payments-service - a request for payment 123")


def test_same_pact_interaction_has_the_same_test_id_on_different_commits():
    first = parse_junit_xml(f'<testsuite name="s">{pact_case("bc517d6", "a request for payment 123")}</testsuite>')
    second = parse_junit_xml(f'<testsuite name="s">{pact_case("local-5b9f945-dirty-1797577549", "a request for payment 123")}</testsuite>')
    other = parse_junit_xml(f'<testsuite name="s">{pact_case("bc517d6", "a request for payment 999")}</testsuite>')

    assert first[0].test_id == second[0].test_id
    assert first[0].test_id != other[0].test_id


@pytest.mark.parametrize("name", [
    "test_rejects_empty_cart[guest]",
    "rejectsInvalidAmountOrCurrencyWith422(String, String, String)[1]",
    "Pact between checkout-service and payments-service - already without a version",
])
def test_leaves_other_test_names_unchanged(name):
    [result] = parse_junit_xml(f'<testsuite name="s"><testcase classname="c" name="{name}"/></testsuite>')

    assert result.name == name
