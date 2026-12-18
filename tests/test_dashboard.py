import json

import pytest

from flake_triage import db
from flake_triage.__main__ import main
from flake_triage.dashboard import build_data, render_html, write_site
from flake_triage.models import TestResult

GENERATED_AT = "2026-12-21T06:00:00+00:00"


def save(conn, run_id, sha, results, repo="owner/app", created="2026-12-01T10:00:00Z"):
    run = {"id": run_id, "run_attempt": 1, "head_sha": sha, "created_at": created}
    db.save_run(conn, repo, run, [("reports", "r.xml", "junit", r) for r in results])


def result(test, outcome, message=""):
    return TestResult(f"c::{test}", "s", test, outcome, message=message)


def classify_row(conn, test_id, category, verified, model="qwen2.5:3b"):
    rid = conn.execute("SELECT id FROM test_results WHERE test_id = ? AND outcome = 'failed' LIMIT 1",
                       (test_id,)).fetchone()[0]
    with conn:
        conn.execute("""INSERT INTO classifications (result_id, model, category, reason, reason_verified, classified_at)
                        VALUES (?, ?, ?, 'r', ?, 't')""", (rid, model, category, verified))


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    # same commit twice: "flaky" passes then fails, "stable" passes both times
    save(connection, 1, "sha1", [result("flaky", "passed"), result("stable", "passed")], created="2026-12-01T10:00:00Z")
    save(connection, 2, "sha1", [result("flaky", "failed", "secret stack trace"), result("stable", "passed")],
         created="2026-12-02T10:00:00Z")
    save(connection, 3, "sha2", [result("broken", "failed", "another message")], repo="owner/other")
    yield connection
    connection.close()


def test_totals_count_runs_results_and_failures(conn):
    totals = build_data(conn, GENERATED_AT)["totals"]

    assert (totals["repos"], totals["runs"], totals["results"], totals["failures"]) == (2, 3, 5, 2)


def test_repo_rows_show_runs_commits_and_date_range(conn):
    repo = next(r for r in build_data(conn, GENERATED_AT)["repos"] if r["repo"] == "owner/app")

    assert (repo["runs"], repo["commits"], repo["results"], repo["failures"]) == (2, 1, 4, 1)
    assert (repo["first_run"], repo["last_run"]) == ("2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z")


def test_flake_scores_come_from_the_score_module(conn):
    scores = build_data(conn, GENERATED_AT)["flake_scores"]

    assert [(s["test_id"], s["flake_score"], s["flaky_commits"]) for s in scores] == [
        ("c::flaky", 0.5, 1), ("c::stable", 0.0, 0)]


def test_classifications_are_counted_per_category_with_unverified_reasons(conn):
    classify_row(conn, "c::flaky", "product_bug", verified=1)
    classify_row(conn, "c::broken", "data", verified=0)

    data = build_data(conn, GENERATED_AT)

    assert [(c["repo"], c["category"], c["count"], c["unverified"]) for c in data["classifications"]] == [
        ("owner/app", "product_bug", 1, 0), ("owner/other", "data", 1, 1)]
    assert (data["totals"]["classified"], data["totals"]["unverified_reasons"]) == (2, 1)


def test_page_never_contains_failure_messages_or_model_reasons(conn):
    classify_row(conn, "c::flaky", "product_bug", verified=0)

    page = render_html(build_data(conn, GENERATED_AT))
    raw = json.dumps(build_data(conn, GENERATED_AT))

    for text in ("secret stack trace", "another message"):
        assert text not in page
        assert text not in raw


def test_page_escapes_html_in_test_names():
    conn = db.connect(":memory:")
    save(conn, 1, "s", [result("<script>alert(1)</script>", "passed")])
    save(conn, 2, "s", [result("<script>alert(1)</script>", "failed")])

    page = render_html(build_data(conn, GENERATED_AT))

    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_page_explains_empty_sections():
    page = render_html(build_data(db.connect(":memory:"), GENERATED_AT))

    assert "No runs stored." in page
    assert "no scores yet" in page
    assert "No classifications stored. Unverified reasons: 0." in page


def test_page_is_plain_ascii_html_without_scripts(conn):
    page = render_html(build_data(conn, GENERATED_AT))

    assert page.isascii()
    assert "<script" not in page.lower()
    assert page.startswith("<!DOCTYPE html>")


def test_write_site_writes_index_and_json(conn, tmp_path):
    write_site(conn, tmp_path / "site", GENERATED_AT)

    data = json.loads((tmp_path / "site" / "data.json").read_text(encoding="utf-8"))
    assert data["generated_at"] == GENERATED_AT
    assert "<h1>ci-flake-triage</h1>" in (tmp_path / "site" / "index.html").read_text(encoding="utf-8")


def test_dashboard_command_exits_1_when_nothing_was_fetched(tmp_path, capsys):
    path = str(tmp_path / "empty.db")

    assert main(["--db", path, "dashboard", "--out", str(tmp_path / "site")]) == 1
    assert "no test results stored" in capsys.readouterr().err
    assert main(["--db", path, "dashboard", "--out", str(tmp_path / "site"), "--allow-empty"]) == 0


def test_dashboard_command_reports_what_it_wrote(tmp_path, capsys):
    path = str(tmp_path / "f.db")
    conn = db.connect(path)
    save(conn, 1, "s", [result("a", "passed")])
    conn.close()

    assert main(["--db", path, "dashboard", "--out", str(tmp_path / "site")]) == 0
    assert "1 repos, 1 runs, 1 results, 0 scored tests, 0 classified (0 unverified reasons)" in capsys.readouterr().out
