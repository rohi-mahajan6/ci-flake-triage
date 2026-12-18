"""Read workflow runs and their test-report artifacts from the GitHub REST API.

The token comes from the GH_TOKEN environment variable only. Use a fine-grained token
with read access to Actions and Metadata on the repos you fetch.
"""

import io
import re
import zipfile
from dataclasses import dataclass, field

import httpx

from . import db
from .parsers import parse_report

API = "https://api.github.com"
USER_AGENT = "ci-flake-triage"
MAX_REPORT_BYTES = 50 * 1024 * 1024
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, token, base_url=API, transport=None, timeout=30.0):
        if not token:
            raise GitHubError("GH_TOKEN is not set")
        self._http = httpx.Client(
            base_url=base_url,
            transport=transport,
            timeout=timeout,
            follow_redirects=True,  # artifact downloads redirect to blob storage
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": USER_AGENT,
            },
        )

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _get(self, url, **params):
        response = self._http.get(url, params=params or None)
        if response.status_code in (403, 429) and response.headers.get("x-ratelimit-remaining") == "0":
            raise GitHubError(
                f"rate limit reached; resets at epoch {response.headers.get('x-ratelimit-reset')}")
        if response.status_code >= 400:
            raise GitHubError(f"GET {response.request.url} -> {response.status_code}: {response.text[:300]}")
        return response

    def list_runs(self, repo, max_runs, branch=None):
        """Completed workflow runs, newest first, up to max_runs."""
        runs = []
        page = 1
        per_page = min(100, max_runs)
        while len(runs) < max_runs:
            params = {"status": "completed", "per_page": per_page, "page": page}
            if branch:
                params["branch"] = branch
            batch = self._get(f"/repos/{repo}/actions/runs", **params).json().get("workflow_runs", [])
            runs.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return runs[:max_runs]

    def list_artifacts(self, repo, run_id):
        artifacts = []
        page = 1
        while True:
            body = self._get(f"/repos/{repo}/actions/runs/{run_id}/artifacts", per_page=100, page=page).json()
            batch = body.get("artifacts", [])
            artifacts.extend(batch)
            if len(artifacts) >= body.get("total_count", 0) or not batch:
                return artifacts
            page += 1

    def download_artifact(self, repo, artifact_id):
        return self._get(f"/repos/{repo}/actions/artifacts/{artifact_id}/zip").content


@dataclass
class FetchSummary:
    runs_listed: int = 0
    runs_saved: int = 0
    runs_already_stored: int = 0
    artifacts_read: int = 0
    artifacts_expired: int = 0
    report_files: int = 0
    results: int = 0
    saved_run_ids: list = field(default_factory=list)


def read_reports(zip_bytes):
    """Yield (path, kind, results) for every JUnit XML or Playwright JSON file in a zip."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.file_size > MAX_REPORT_BYTES:
                continue
            kind, results = parse_report(info.filename, archive.read(info))
            if kind:
                yield info.filename, kind, results


def fetch_repo(client, conn, repo, max_runs=50, branch=None, refetch=False):
    """Fetch completed runs for one repo and store them with their test results.

    Only the latest attempt of each run is read: the artifacts API does not say which
    attempt uploaded an artifact. Runs already stored are skipped unless refetch is set."""
    if not REPO_PATTERN.match(repo):
        raise GitHubError(f"repo must look like owner/name, got {repo!r}")
    summary = FetchSummary()
    runs = client.list_runs(repo, max_runs, branch)
    summary.runs_listed = len(runs)
    for run in runs:
        attempt = run.get("run_attempt", 1)
        if not refetch and db.has_run(conn, repo, run["id"], attempt):
            summary.runs_already_stored += 1
            continue
        rows = []
        for artifact in client.list_artifacts(repo, run["id"]):
            if artifact.get("expired"):
                summary.artifacts_expired += 1
                continue
            summary.artifacts_read += 1
            zip_bytes = client.download_artifact(repo, artifact["id"])
            for path, kind, results in read_reports(zip_bytes):
                summary.report_files += 1
                rows.extend((artifact["name"], path, kind, r) for r in results)
        db.save_run(conn, repo, run, rows)
        summary.runs_saved += 1
        summary.results += len(rows)
        summary.saved_run_ids.append(run["id"])
    return summary
