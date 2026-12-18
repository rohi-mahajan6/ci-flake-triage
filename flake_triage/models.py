from dataclasses import dataclass

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
SKIPPED = "skipped"

# outcomes that count as a failed execution when scoring
FAILING = frozenset({FAILED, ERROR})


@dataclass(frozen=True)
class TestResult:
    """One execution of one test, as read from a report file.

    test_id is stable across runs of the same test: "<classname or file>::<name>".
    retry is the attempt number inside a single CI run (Playwright retries); 0 otherwise.
    """

    __test__ = False  # the name starts with "Test"; keep pytest from collecting it

    test_id: str
    suite: str
    name: str
    outcome: str
    duration_s: float = 0.0
    message: str = ""
    retry: int = 0
