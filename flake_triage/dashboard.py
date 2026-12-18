"""Static dashboard: one HTML page and a JSON file built from the SQLite database.

The page shows counts, flake scores and classification categories. It never includes failure
messages or model reasons, because it is published on GitHub Pages.
"""

import html
import json
from datetime import datetime, timezone
from pathlib import Path

from .score import score

CATEGORY_ORDER = ("product_bug", "environment", "locator", "data", "unclassified")


def build_data(conn, generated_at=None):
    generated_at = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    repos = [dict(r) for r in conn.execute(
        """SELECT r.repo,
                  count(DISTINCT r.run_id || '-' || r.run_attempt) AS runs,
                  count(DISTINCT r.head_sha) AS commits,
                  min(r.created_at) AS first_run,
                  max(r.created_at) AS last_run,
                  (SELECT count(*) FROM test_results t WHERE t.repo = r.repo) AS results,
                  (SELECT count(*) FROM test_results t WHERE t.repo = r.repo
                     AND t.outcome IN ('failed', 'error')) AS failures
           FROM runs r GROUP BY r.repo ORDER BY r.repo""")]

    scores = [
        {"repo": s.repo, "test_id": s.test_id, "flake_score": round(s.flake_score, 4),
         "flaky_commits": s.flaky_commits, "rerun_commits": s.rerun_commits,
         "executions": s.executions, "flaky_failures": s.flaky_failures}
        for s in score(conn.execute("SELECT repo, test_id, head_sha, outcome FROM test_results"))
    ]

    classifications = [dict(r) for r in conn.execute(
        """SELECT t.repo, c.model, c.category, count(*) AS count,
                  sum(CASE WHEN c.reason_verified = 1 THEN 0 ELSE 1 END) AS unverified
           FROM classifications c JOIN test_results t ON t.id = c.result_id
           GROUP BY t.repo, c.model, c.category""")]
    rank = {c: i for i, c in enumerate(CATEGORY_ORDER)}
    classifications.sort(key=lambda c: (c["repo"], c["model"], rank.get(c["category"], 99)))

    return {
        "generated_at": generated_at,
        "totals": {
            "repos": len(repos),
            "runs": sum(r["runs"] for r in repos),
            "results": sum(r["results"] for r in repos),
            "failures": sum(r["failures"] for r in repos),
            "scored_tests": len(scores),
            "flaky_tests": sum(1 for s in scores if s["flaky_commits"]),
            "classified": sum(c["count"] for c in classifications),
            "unverified_reasons": sum(c["unverified"] for c in classifications),
        },
        "repos": repos,
        "flake_scores": scores,
        "classifications": classifications,
    }


def _e(value):
    return html.escape("" if value is None else str(value), quote=True)


def _table(headers, rows, numeric=()):
    head = "".join(f'<th class="num">{_e(h)}</th>' if i in numeric else f"<th>{_e(h)}</th>"
                   for i, h in enumerate(headers))
    body = "".join(
        "<tr>" + "".join(f'<td class="num">{_e(v)}</td>' if i in numeric else f"<td>{_e(v)}</td>"
                         for i, v in enumerate(row)) + "</tr>"
        for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


STYLE = """
body { font: 15px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 70rem; padding: 0 1rem; color: #1f2328; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.15rem; margin-top: 2rem; }
table { border-collapse: collapse; width: 100%; margin: .5rem 0; }
th, td { border-bottom: 1px solid #d0d7de; padding: .35rem .5rem; text-align: left; vertical-align: top; }
th { background: #f6f8fa; } td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td { word-break: break-word; } .note { color: #59636e; } code { font-size: .9em; }
"""


def render_html(data, flake_limit=100):
    t = data["totals"]
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>ci-flake-triage</title>",
        f"<style>{STYLE}</style></head><body>",
        "<h1>ci-flake-triage</h1>",
        f'<p class="note">Generated {_e(data["generated_at"])}. '
        f'{t["repos"]} repos, {t["runs"]} runs, {t["results"]} test results, {t["failures"]} failures. '
        'Raw data: <a href="data.json">data.json</a>.</p>',
        "<h2>Repos</h2>",
    ]
    if data["repos"]:
        parts.append(_table(
            ["Repo", "Runs", "Commits", "Results", "Failures", "First run", "Last run"],
            [(r["repo"], r["runs"], r["commits"], r["results"], r["failures"], r["first_run"], r["last_run"])
             for r in data["repos"]],
            numeric=(1, 2, 3, 4)))
    else:
        parts.append('<p class="note">No runs stored.</p>')

    parts.append("<h2>Flake scores</h2>")
    parts.append('<p class="note">Score = failures on commits where the test both passed and failed, '
                 "divided by all executions on commits where it ran more than once. "
                 "Tests that ran once per commit have no score.</p>")
    if data["flake_scores"]:
        shown = data["flake_scores"][:flake_limit]
        parts.append(_table(
            ["Score", "Flaky / rerun commits", "Executions", "Flaky failures", "Repo", "Test"],
            [(f'{s["flake_score"]:.3f}', f'{s["flaky_commits"]} / {s["rerun_commits"]}', s["executions"],
              s["flaky_failures"], s["repo"], s["test_id"]) for s in shown],
            numeric=(0, 1, 2, 3)))
        if len(data["flake_scores"]) > flake_limit:
            parts.append(f'<p class="note">Showing {flake_limit} of {len(data["flake_scores"])}; '
                         "the rest are in data.json.</p>")
    else:
        parts.append('<p class="note">No test ran more than once on the same commit, so there are no scores yet.</p>')

    parts.append("<h2>Failure classifications</h2>")
    parts.append('<p class="note">Classified locally with Ollama; CI does not run the model. '
                 "A reason is unverified when it does not quote the failure message.</p>")
    if data["classifications"]:
        parts.append(_table(
            ["Repo", "Model", "Category", "Failures", "Unverified reasons"],
            [(c["repo"], c["model"], c["category"], c["count"], c["unverified"]) for c in data["classifications"]],
            numeric=(3, 4)))
        parts.append(f'<p class="note">Total: {t["classified"]} classified, '
                     f'{t["unverified_reasons"]} with an unverified reason.</p>')
    else:
        parts.append('<p class="note">No classifications stored. Unverified reasons: 0.</p>')

    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


def write_site(conn, out_dir, generated_at=None):
    data = build_data(conn, generated_at)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_html(data), encoding="utf-8")
    (out / "data.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return data
