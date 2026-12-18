"""Command line entry point.

    python -m flake_triage fetch --repo owner/name [--max-runs 50] [--branch main]
    python -m flake_triage score [--repo owner/name] [--limit 20]
    python -m flake_triage classify [--repo owner/name] [--limit 50] [--model qwen2.5:3b]
    python -m flake_triage dashboard [--out site] [--allow-empty]
"""

import argparse
import os
import sys

from . import db
from .classify import DEFAULT_MODEL, DEFAULT_OLLAMA_URL, ClassifierError, OllamaModel, classify_stored_failures
from .dashboard import write_site
from .github import GitHubClient, GitHubError, fetch_repo
from .score import score


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m flake_triage")
    parser.add_argument("--db", help=f"SQLite file (default: $FLAKE_TRIAGE_DB or {db.DEFAULT_DB})")
    commands = parser.add_subparsers(dest="command", required=True)

    fetch = commands.add_parser("fetch", help="store completed runs and their test reports")
    fetch.add_argument("--repo", action="append", default=[],
                       help="owner/name; repeat for more than one repo")
    fetch.add_argument("--repos-file", help="file with one owner/name per line; # starts a comment")
    fetch.add_argument("--max-runs", type=int, default=50, help="newest completed runs to read (default 50)")
    fetch.add_argument("--branch", help="only runs on this branch")
    fetch.add_argument("--refetch", action="store_true", help="read runs that are already stored again")

    sc = commands.add_parser("score", help="print flake scores from stored results")
    sc.add_argument("--repo", help="only this owner/name")
    sc.add_argument("--limit", type=int, default=20, help="rows to print (default 20)")

    cl = commands.add_parser("classify", help="sort stored failures by cause with a local Ollama model")
    cl.add_argument("--repo", help="only this owner/name")
    cl.add_argument("--limit", type=int, default=50, help="failures to classify in this call (default 50)")
    cl.add_argument("--model", default=DEFAULT_MODEL, help=f"Ollama model (default {DEFAULT_MODEL})")
    cl.add_argument("--ollama-url", default=os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA_URL),
                    help=f"default: $OLLAMA_URL or {DEFAULT_OLLAMA_URL}")

    dash = commands.add_parser("dashboard", help="write index.html and data.json for GitHub Pages")
    dash.add_argument("--out", default="site", help="output folder (default site)")
    dash.add_argument("--allow-empty", action="store_true",
                      help="write the page even when no test results are stored (default: exit 1)")
    return parser


def read_repos_file(path):
    repos = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                repos.append(line)
    return repos


def cmd_dashboard(args, conn):
    data = write_site(conn, args.out)
    t = data["totals"]
    print(f"wrote {args.out}/index.html and {args.out}/data.json: {t['repos']} repos, {t['runs']} runs, "
          f"{t['results']} results, {t['scored_tests']} scored tests, {t['classified']} classified "
          f"({t['unverified_reasons']} unverified reasons)")
    if t["results"] == 0 and not args.allow_empty:
        print("error: no test results stored; nothing was fetched", file=sys.stderr)
        return 1
    return 0


def make_model(args):
    return OllamaModel(args.model, args.ollama_url)


def cmd_classify(args, conn):
    model = make_model(args)
    try:
        done = classify_stored_failures(conn, model, args.repo, args.limit)
    except ClassifierError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        model.close()
    if not done:
        print("no unclassified failures")
        return 0
    counts = {}
    for _, result in done:
        counts[result.category] = counts.get(result.category, 0) + 1
    verified = sum(1 for _, result in done if result.reason_verified)
    print(f"classified {len(done)} failures with {args.model}: "
          + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
          + f"; reasons verified {verified}/{len(done)}")
    return 0


def cmd_fetch(args, conn):
    repos = list(args.repo) + (read_repos_file(args.repos_file) if args.repos_file else [])
    if not repos:
        print("error: give --repo owner/name or --repos-file", file=sys.stderr)
        return 2
    token = os.environ.get("GH_TOKEN", "")
    try:
        with GitHubClient(token) as client:
            for repo in repos:
                s = fetch_repo(client, conn, repo, args.max_runs, args.branch, args.refetch)
                print(f"{repo}: {s.runs_listed} runs listed, {s.runs_saved} saved, "
                      f"{s.runs_already_stored} already stored, {s.artifacts_read} artifacts read, "
                      f"{s.artifacts_expired} expired, {s.report_files} report files, {s.results} results")
    except GitHubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_score(args, conn):
    scores = score(db.executions(conn, args.repo))
    if not scores:
        print("no test ran more than once on the same commit; nothing to score")
        return 0
    print(f"{'score':>6}  {'flaky/rerun commits':>19}  {'execs':>5}  {'fails':>5}  test")
    for s in scores[: args.limit]:
        commits = f"{s.flaky_commits}/{s.rerun_commits}"
        print(f"{s.flake_score:6.3f}  {commits:>19}  {s.executions:5d}  {s.flaky_failures:5d}  "
              f"{s.repo} {s.test_id}")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    conn = db.connect(args.db)
    try:
        return {"fetch": cmd_fetch, "score": cmd_score, "classify": cmd_classify,
                "dashboard": cmd_dashboard}[args.command](args, conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
