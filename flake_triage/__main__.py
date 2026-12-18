"""Command line entry point.

    python -m flake_triage fetch --repo owner/name [--max-runs 50] [--branch main]
    python -m flake_triage score [--repo owner/name] [--limit 20]
"""

import argparse
import os
import sys

from . import db
from .github import GitHubClient, GitHubError, fetch_repo
from .score import score


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m flake_triage")
    parser.add_argument("--db", help=f"SQLite file (default: $FLAKE_TRIAGE_DB or {db.DEFAULT_DB})")
    commands = parser.add_subparsers(dest="command", required=True)

    fetch = commands.add_parser("fetch", help="store completed runs and their test reports")
    fetch.add_argument("--repo", required=True, action="append",
                       help="owner/name; repeat for more than one repo")
    fetch.add_argument("--max-runs", type=int, default=50, help="newest completed runs to read (default 50)")
    fetch.add_argument("--branch", help="only runs on this branch")
    fetch.add_argument("--refetch", action="store_true", help="read runs that are already stored again")

    sc = commands.add_parser("score", help="print flake scores from stored results")
    sc.add_argument("--repo", help="only this owner/name")
    sc.add_argument("--limit", type=int, default=20, help="rows to print (default 20)")
    return parser


def cmd_fetch(args, conn):
    token = os.environ.get("GH_TOKEN", "")
    try:
        with GitHubClient(token) as client:
            for repo in args.repo:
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
        return {"fetch": cmd_fetch, "score": cmd_score}[args.command](args, conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
