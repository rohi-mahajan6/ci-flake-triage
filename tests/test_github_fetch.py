"""Fetcher tests against a fake GitHub API (httpx.MockTransport). No network."""

import io
import zipfile

import httpx
import pytest

from flake_triage import db
from flake_triage.github import GitHubClient, GitHubError, fetch_repo, read_reports

REPO = "owner/app"
TOKEN = "test-token"


def make_zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def run(run_id, sha, attempt=1):
    return {
        "id": run_id, "run_attempt": attempt, "head_sha": sha, "head_branch": "main",
        "event": "push", "name": "ci", "status": "completed", "conclusion": "success",
        "created_at": "2026-12-01T10:00:00Z",
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


class FakeGitHub:
    """Serves runs, artifact lists and artifact zips; records every request."""

    def __init__(self, runs, artifacts, zips):
        self.runs, self.artifacts, self.zips = runs, artifacts, zips
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if path == f"/repos/{REPO}/actions/runs":
            page = int(request.url.params.get("page", 1))
            per_page = int(request.url.params["per_page"])
            batch = self.runs[(page - 1) * per_page: page * per_page]
            return httpx.Response(200, json={"total_count": len(self.runs), "workflow_runs": batch})
        if path.endswith("/artifacts") and "/runs/" in path:
            run_id = int(path.split("/")[-2])
            items = self.artifacts.get(run_id, [])
            return httpx.Response(200, json={"total_count": len(items), "artifacts": items})
        if path.endswith("/zip"):
            artifact_id = int(path.split("/")[-2])
            # the real API answers with a redirect to blob storage
            return httpx.Response(302, headers={"Location": f"https://blob.example.test/{artifact_id}.zip"})
        if request.url.host == "blob.example.test":
            artifact_id = int(path.strip("/").split(".")[0])
            return httpx.Response(200, content=self.zips[artifact_id])
        return httpx.Response(404, json={"message": "Not Found"})


JUNIT_PASS = b'<testsuite name="s"><testcase classname="c" name="t"/></testsuite>'
JUNIT_FAIL = b'<testsuite name="s"><testcase classname="c" name="t"><failure message="boom"/></testcase></testsuite>'


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def client_for(fake):
    return GitHubClient(TOKEN, transport=httpx.MockTransport(fake))


def test_stores_runs_and_results_from_junit_artifacts(conn):
    fake = FakeGitHub(
        runs=[run(2, "sha1"), run(1, "sha1")],
        artifacts={1: [{"id": 11, "name": "unit-test-reports", "expired": False}],
                   2: [{"id": 21, "name": "unit-test-reports", "expired": False}]},
        zips={11: make_zip({"surefire-reports/TEST-c.xml": JUNIT_PASS}),
              21: make_zip({"surefire-reports/TEST-c.xml": JUNIT_FAIL})},
    )

    with client_for(fake) as client:
        summary = fetch_repo(client, conn, REPO)

    assert (summary.runs_saved, summary.artifacts_read, summary.report_files, summary.results) == (2, 2, 2, 2)
    rows = conn.execute("SELECT run_id, head_sha, artifact_name, test_id, outcome FROM test_results ORDER BY run_id").fetchall()
    assert [tuple(r) for r in rows] == [
        (1, "sha1", "unit-test-reports", "c::t", "passed"),
        (2, "sha1", "unit-test-reports", "c::t", "failed"),
    ]


def test_keeps_the_raw_run_object(conn):
    fake = FakeGitHub(runs=[run(5, "sha9")], artifacts={}, zips={})

    with client_for(fake) as client:
        fetch_repo(client, conn, REPO)

    raw = conn.execute("SELECT raw_json, html_url FROM runs").fetchone()
    assert '"head_sha": "sha9"' in raw["raw_json"]
    assert raw["html_url"].endswith("/actions/runs/5")


def test_sends_the_token_to_the_api_but_not_to_blob_storage(conn):
    fake = FakeGitHub(
        runs=[run(1, "sha1")],
        artifacts={1: [{"id": 11, "name": "reports", "expired": False}]},
        zips={11: make_zip({"r.xml": JUNIT_PASS})},
    )

    with client_for(fake) as client:
        fetch_repo(client, conn, REPO)

    api = [r for r in fake.requests if r.url.host == "api.github.com"]
    blob = [r for r in fake.requests if r.url.host == "blob.example.test"]
    assert api and all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in api)
    assert blob and all("Authorization" not in r.headers for r in blob)


def test_skips_expired_artifacts_and_files_that_are_not_reports(conn):
    fake = FakeGitHub(
        runs=[run(1, "sha1")],
        artifacts={1: [{"id": 11, "name": "old", "expired": True},
                       {"id": 12, "name": "mixed", "expired": False}]},
        zips={12: make_zip({"report.xml": JUNIT_PASS, "build.log": b"log", "package.json": b"{}"})},
    )

    with client_for(fake) as client:
        summary = fetch_repo(client, conn, REPO)

    assert (summary.artifacts_expired, summary.artifacts_read, summary.report_files, summary.results) == (1, 1, 1, 1)


def test_does_not_fetch_a_stored_run_again_unless_asked(conn):
    fake = FakeGitHub(
        runs=[run(1, "sha1")],
        artifacts={1: [{"id": 11, "name": "reports", "expired": False}]},
        zips={11: make_zip({"r.xml": JUNIT_PASS})},
    )
    with client_for(fake) as client:
        fetch_repo(client, conn, REPO)
        again = fetch_repo(client, conn, REPO)
        refetched = fetch_repo(client, conn, REPO, refetch=True)

    assert (again.runs_saved, again.runs_already_stored) == (0, 1)
    assert refetched.runs_saved == 1
    # refetch replaces rows instead of adding duplicates
    assert conn.execute("SELECT count(*) FROM test_results").fetchone()[0] == 1


def test_a_new_attempt_of_a_run_is_stored_as_its_own_execution(conn):
    fake = FakeGitHub(runs=[run(1, "sha1")], artifacts={1: [{"id": 11, "name": "r", "expired": False}]},
                      zips={11: make_zip({"r.xml": JUNIT_FAIL})})
    with client_for(fake) as client:
        fetch_repo(client, conn, REPO)
        fake.runs = [run(1, "sha1", attempt=2)]
        fake.zips[11] = make_zip({"r.xml": JUNIT_PASS})
        fetch_repo(client, conn, REPO)

    rows = conn.execute("SELECT run_attempt, outcome FROM test_results ORDER BY run_attempt").fetchall()
    assert [tuple(r) for r in rows] == [(1, "failed"), (2, "passed")]


def test_pages_through_runs_up_to_max_runs(conn):
    fake = FakeGitHub(runs=[run(i, f"sha{i}") for i in range(1, 8)], artifacts={}, zips={})

    with client_for(fake) as client:
        runs = client.list_runs(REPO, max_runs=5)

    assert [r["id"] for r in runs] == [1, 2, 3, 4, 5]
    with client_for(fake) as client:
        assert len(client.list_runs(REPO, max_runs=3)) == 3


def test_missing_token_is_an_error():
    with pytest.raises(GitHubError, match="GH_TOKEN is not set"):
        GitHubClient("")


def test_rejects_a_repo_that_is_not_owner_slash_name(conn):
    fake = FakeGitHub(runs=[], artifacts={}, zips={})
    with client_for(fake) as client, pytest.raises(GitHubError, match="owner/name"):
        fetch_repo(client, conn, "https://github.com/owner/app")


def test_reports_rate_limit_with_reset_time(conn):
    def limited(request):
        return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000000"},
                              json={"message": "API rate limit exceeded"})

    with GitHubClient(TOKEN, transport=httpx.MockTransport(limited)) as client:
        with pytest.raises(GitHubError, match="rate limit reached; resets at epoch 1800000000"):
            fetch_repo(client, conn, REPO)


def test_api_errors_include_status_and_url(conn):
    with GitHubClient(TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="Not Found"))) as client:
        with pytest.raises(GitHubError, match=r"/repos/owner/app/actions/runs.* -> 404"):
            fetch_repo(client, conn, REPO)


def test_read_reports_finds_junit_and_playwright_files(fixture_bytes):
    archive = make_zip({
        "a/TEST-x.xml": fixture_bytes("surefire-report.xml"),
        "b/results.json": fixture_bytes("playwright-report.json"),
        "c/readme.txt": b"hello",
    })

    found = {path: (kind, len(results)) for path, kind, results in read_reports(archive)}

    assert found == {"a/TEST-x.xml": ("junit", 4), "b/results.json": ("playwright", 6)}
