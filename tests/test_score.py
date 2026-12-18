import pytest

from flake_triage.score import score

REPO = "owner/app"


def runs(test_id, sha, *outcomes, repo=REPO):
    """One row per execution of test_id on commit sha."""
    return [{"repo": repo, "test_id": test_id, "head_sha": sha, "outcome": o} for o in outcomes]


def only(scores, test_id):
    [s] = [s for s in scores if s.test_id == test_id]
    return s


def test_pass_and_fail_on_the_same_commit_is_flaky():
    s = only(score(runs("t", "sha1", "passed", "failed")), "t")

    assert s.flake_score == pytest.approx(0.5)
    assert (s.rerun_commits, s.flaky_commits, s.executions, s.flaky_failures) == (1, 1, 2, 1)


def test_failing_every_rerun_of_a_commit_is_not_flaky():
    s = only(score(runs("t", "sha1", "failed", "failed", "error")), "t")

    assert s.flake_score == 0.0
    assert s.flaky_commits == 0
    assert s.consistent_failures == 3


def test_passing_every_rerun_scores_zero():
    s = only(score(runs("t", "sha1", "passed", "passed")), "t")

    assert s.flake_score == 0.0
    assert s.executions == 2


def test_a_single_run_per_commit_gets_no_score():
    rows = runs("t", "sha1", "failed") + runs("t", "sha2", "passed") + runs("t", "sha3", "failed")

    assert score(rows) == []


def test_flaky_failures_count_against_all_rerun_executions():
    rows = (
        runs("t", "sha1", "failed", "passed", "passed")  # flaky: 1 failure in 3
        + runs("t", "sha2", "passed", "passed")          # stable
        + runs("t", "sha3", "failed", "failed")          # consistent failure, not a flake
        + runs("t", "sha4", "failed")                    # ran once: not a rerun group
    )

    s = only(score(rows), "t")

    assert s.executions == 7
    assert s.flaky_failures == 1
    assert s.flake_score == pytest.approx(1 / 7)
    assert (s.rerun_commits, s.flaky_commits, s.consistent_failures) == (3, 1, 2)


def test_errors_count_as_failures_and_skips_are_ignored():
    rows = runs("t", "sha1", "error", "passed", "skipped", "skipped")

    s = only(score(rows), "t")

    assert s.executions == 2
    assert s.flaky_failures == 1


def test_skipped_runs_do_not_make_a_rerun_group():
    assert score(runs("t", "sha1", "passed", "skipped")) == []


def test_same_test_name_in_different_repos_is_scored_separately():
    rows = runs("t", "sha1", "passed", "failed", repo="a/one") + runs("t", "sha1", "passed", "passed", repo="b/two")

    scores = {s.repo: s.flake_score for s in score(rows)}

    assert scores == {"a/one": pytest.approx(0.5), "b/two": 0.0}


def test_orders_by_score_then_by_flaky_commits():
    rows = (
        runs("rare", "s1", "passed", "passed", "passed", "failed")  # 0.25
        + runs("often", "s1", "failed", "passed")                   # 0.5
        + runs("often", "s2", "failed", "passed")
        + runs("once", "s1", "failed", "passed")                    # 0.5, fewer flaky commits
        + runs("stable", "s1", "passed", "passed")                  # 0.0
    )

    assert [s.test_id for s in score(rows)] == ["often", "once", "rare", "stable"]


def test_no_rows_gives_no_scores():
    assert score([]) == []
