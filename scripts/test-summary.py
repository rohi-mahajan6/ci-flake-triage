#!/usr/bin/env python3
"""Summarise JUnit XML reports (surefire/failsafe) for a CI job.

Writes a Markdown table of tests run, failures, errors and skipped per suite to
$GITHUB_STEP_SUMMARY (and stdout). Optionally lists the pact interactions a provider
verification ran and the can-i-deploy answer.

Exits 1 if any suite ran 0 tests: a green job that tested nothing is a failure.

  test-summary.py --title "Unit tests" \
      --suite "unit tests=*/target/surefire-reports/TEST-*.xml" \
      [--interactions "provider verification"] [--can-i-deploy can-i-deploy.txt]

A suite is LABEL=GLOB[,GLOB...]. --interactions names the suite whose test cases are
pact verifications (surefire must report JUnit display names; see the root pom.xml).
"""
import argparse
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# display name of a Pact JUnit 5 verification:
#   "... Pact between checkout-service (<version>) and payments-service - <description>"
PACT_CASE = re.compile(r"Pact between (\S+) \([^)]*\) and (\S+) - (.+)$")


def parse_suite(spec):
    label, sep, patterns = spec.partition("=")
    if not sep or not label or not patterns:
        sys.exit(f"bad --suite {spec!r}: expected LABEL=GLOB[,GLOB...]")
    files = sorted({f for p in patterns.split(",") for f in glob.glob(p.strip(), recursive=True)})
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    cases = []
    for path in files:
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else root.iter("testsuite")
        for suite in suites:
            for key in totals:
                totals[key] += int(suite.get(key, 0) or 0)
            for case in suite.iter("testcase"):
                if case.find("failure") is not None or case.find("error") is not None:
                    outcome = "failed"
                elif case.find("skipped") is not None:
                    outcome = "skipped"
                else:
                    outcome = "passed"
                cases.append((case.get("name", ""), outcome))
    return {"label": label, "files": len(files), "cases": cases, **totals}


def can_i_deploy_answer(path):
    """yes / no from the can-i-deploy output. A missing file means the step never ran
    (an earlier step failed); that is reported, and on its own does not fail the summary."""
    if not os.path.isfile(path):
        return "not run"
    with open(path, encoding="utf-8", errors="replace") as f:
        text = ANSI.sub("", f.read())
    if "Computer says yes" in text:
        return "yes"
    if "Computer says no" in text:
        return "no"
    return "no answer in output"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", required=True)
    parser.add_argument("--suite", action="append", required=True)
    parser.add_argument("--interactions", help="label of the suite holding pact verifications")
    parser.add_argument("--can-i-deploy", dest="can_i_deploy", help="file with can-i-deploy output")
    args = parser.parse_args()

    suites = [parse_suite(spec) for spec in args.suite]
    lines = [f"### {args.title}", "",
             "| Suite | Tests run | Failures | Errors | Skipped | Report files |",
             "|---|---:|---:|---:|---:|---:|"]
    for s in suites:
        lines.append(f"| {s['label']} | {s['tests']} | {s['failures']} | {s['errors']} | {s['skipped']} | {s['files']} |")

    if args.interactions:
        verified = next((s for s in suites if s["label"] == args.interactions), None)
        if verified is None:
            sys.exit(f"--interactions {args.interactions!r} is not one of the --suite labels")
        lines += ["", "**Pact interactions verified**", ""]
        listed = 0
        for name, outcome in verified["cases"]:
            match = PACT_CASE.search(name)
            if match:
                consumer, provider, description = match.groups()
                mark = {"passed": "PASS", "failed": "FAIL"}.get(outcome, "SKIPPED")
                lines.append(f"- {mark} {consumer} -> {provider}: {description}")
                listed += 1
        if listed == 0:
            lines.append("- none found in the reports")

    if args.can_i_deploy:
        answer = can_i_deploy_answer(args.can_i_deploy)
        lines += ["", f"**can-i-deploy:** {answer}"]

    empty = [s["label"] for s in suites if s["tests"] == 0]
    if empty:
        lines += ["", f"FAIL **0 tests ran in: {', '.join(empty)}.** Treated as a failure."]

    report = "\n".join(lines) + "\n"
    print(report)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(report + "\n")
    return 1 if empty else 0


if __name__ == "__main__":
    sys.exit(main())
