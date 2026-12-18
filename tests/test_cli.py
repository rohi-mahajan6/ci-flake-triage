from flake_triage import db
from flake_triage.__main__ import main
from flake_triage.models import TestResult


def store(path, run_id, sha, outcome, attempt=1):
    conn = db.connect(path)
    run = {"id": run_id, "run_attempt": attempt, "head_sha": sha}
    db.save_run(conn, "owner/app", run, [("reports", "r.xml", "junit", TestResult("c::t", "s", "t", outcome))])
    conn.close()


def test_score_prints_flaky_test_with_counts(tmp_path, capsys):
    path = str(tmp_path / "f.db")
    store(path, 1, "sha1", "passed")
    store(path, 2, "sha1", "failed")

    assert main(["--db", path, "score"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["score", "flaky/rerun", "commits", "execs", "fails", "test"]
    assert out[1].split() == ["0.500", "1/1", "2", "1", "owner/app", "c::t"]


def test_score_says_so_when_nothing_ran_twice(tmp_path, capsys):
    path = str(tmp_path / "f.db")
    store(path, 1, "sha1", "failed")

    assert main(["--db", path, "score"]) == 0
    assert "nothing to score" in capsys.readouterr().out


def test_fetch_without_token_exits_1_with_a_message(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)

    assert main(["--db", str(tmp_path / "f.db"), "fetch", "--repo", "owner/app"]) == 1
    assert "GH_TOKEN is not set" in capsys.readouterr().err


def test_db_path_comes_from_env_when_not_given(tmp_path, monkeypatch, capsys):
    path = tmp_path / "from-env.db"
    monkeypatch.setenv("FLAKE_TRIAGE_DB", str(path))

    main(["score"])

    assert path.exists()
