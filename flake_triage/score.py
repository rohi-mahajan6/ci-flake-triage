"""Flake score: how often a test fails when the same commit is run more than once.

Executions are grouped by (repo, test_id, head_sha). An execution is one result row:
one CI run attempt, or one retry inside a run (Playwright). Skipped results are ignored.

- A group with 2 or more executions is a rerun group: the same code ran several times.
- A rerun group is mixed when it has at least one pass and at least one failure.
  Same code, different outcome: that is a flake.
- A rerun group that only fails is a consistent failure on that commit (likely a real
  bug). It counts as executions, not as flaky failures.

flake_score = failures in mixed groups / executions in all rerun groups

A test that only ever ran once per commit has no rerun groups and gets no score.
"""

from collections import defaultdict
from dataclasses import dataclass

from .models import FAILING, PASSED


@dataclass(frozen=True)
class FlakeScore:
    repo: str
    test_id: str
    flake_score: float
    rerun_commits: int       # commits with 2+ executions of this test
    flaky_commits: int       # of those, commits with both a pass and a failure
    executions: int          # executions on rerun commits
    flaky_failures: int      # failures on flaky commits
    consistent_failures: int  # failures on commits where every execution failed


def score(rows):
    """rows: iterables or mappings with repo, test_id, head_sha, outcome.
    Returns FlakeScore per test that has at least one rerun group, highest score first."""
    groups = defaultdict(lambda: [0, 0])  # (repo, test_id, sha) -> [passes, failures]
    for row in rows:
        outcome = row["outcome"]
        if outcome == PASSED:
            groups[(row["repo"], row["test_id"], row["head_sha"])][0] += 1
        elif outcome in FAILING:
            groups[(row["repo"], row["test_id"], row["head_sha"])][1] += 1

    per_test = defaultdict(lambda: {"rerun": 0, "flaky": 0, "execs": 0, "flaky_fail": 0, "consistent": 0})
    for (repo, test_id, _sha), (passes, failures) in groups.items():
        if passes + failures < 2:
            continue
        t = per_test[(repo, test_id)]
        t["rerun"] += 1
        t["execs"] += passes + failures
        if passes and failures:
            t["flaky"] += 1
            t["flaky_fail"] += failures
        elif failures:
            t["consistent"] += failures

    scores = [
        FlakeScore(
            repo=repo,
            test_id=test_id,
            flake_score=t["flaky_fail"] / t["execs"],
            rerun_commits=t["rerun"],
            flaky_commits=t["flaky"],
            executions=t["execs"],
            flaky_failures=t["flaky_fail"],
            consistent_failures=t["consistent"],
        )
        for (repo, test_id), t in per_test.items()
    ]
    scores.sort(key=lambda s: (-s.flake_score, -s.flaky_commits, s.repo, s.test_id))
    return scores
