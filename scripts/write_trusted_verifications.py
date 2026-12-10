#!/usr/bin/env python3
"""Post-merge trusted writer for `trusted_verifications/<paper_id>.claims.json` (KAN-269)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b.trusted_verifications import (
    DEFAULT_MAX_RUNTIME_SECONDS,
    parse_paper_ids_arg,
    run_trusted_verifications,
)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paper_dirs", nargs="*", help="Explicit paper directories to verify")
    parser.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--papers-root", default=None, help="Papers directory (default: <repo-root>/papers)")
    parser.add_argument(
        "--verifications-dir",
        default=None,
        help="Output directory outside papers/ (default: <repo-root>/trusted_verifications)",
    )
    parser.add_argument("--before", default=None, help="Base commit SHA for git diff target discovery")
    parser.add_argument("--after", default=None, help="Head commit SHA for git diff target discovery")
    parser.add_argument(
        "--git-range",
        default=None,
        help="Commit range BASE..HEAD for git diff target discovery",
    )
    parser.add_argument(
        "--paper-id",
        action="append",
        default=[],
        help="Target paper_id (may be repeated or comma/space-separated)",
    )
    parser.add_argument("--all", action="store_true", help="Verify every paper entry under papers/")
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Verify any paper missing an artifact or with a stale claims/access hash, and prune deleted papers",
    )
    parser.add_argument(
        "--stage-dir",
        default=None,
        help="Optional directory to stage updated/removed artifact bundle and manifest.json",
    )
    parser.add_argument(
        "--no-verify-licence",
        action="store_true",
        help="Skip online licence verification against PMC mirror / Europe PMC",
    )
    parser.add_argument(
        "--max-runtime-seconds",
        type=float,
        default=DEFAULT_MAX_RUNTIME_SECONDS,
        help="Soft wall-clock budget in seconds before stopping new papers (<=0 disables)",
    )
    parser.add_argument("--json-report", default=None, help="Write structured JSON report to this path")
    parser.add_argument("--json", action="store_true", help="Print structured JSON report to stdout")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    before = args.before
    after = args.after
    if args.git_range:
        if ".." not in args.git_range:
            print(f"error: --git-range must be BASE..HEAD, got {args.git_range!r}", file=sys.stderr)
            return 3
        before, after = args.git_range.split("..", 1)

    try:
        paper_ids = parse_paper_ids_arg(args.paper_id)
        report = run_trusted_verifications(
            repo_root=Path(args.repo_root),
            papers_root=Path(args.papers_root) if args.papers_root else None,
            verifications_dir=Path(args.verifications_dir) if args.verifications_dir else None,
            before=before,
            after=after,
            paper_ids=paper_ids or None,
            paper_dirs=[Path(p) for p in args.paper_dirs] if args.paper_dirs else None,
            all_papers=args.all,
            reconcile=args.reconcile,
            stage_dir=Path(args.stage_dir) if args.stage_dir else None,
            verify_licence=not args.no_verify_licence,
            max_runtime_seconds=args.max_runtime_seconds if args.max_runtime_seconds > 0 else None,
        )
    except Exception as exc:
        print(f"trusted verifications failed: {exc}", file=sys.stderr)
        return 1

    if args.json_report:
        Path(args.json_report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"trusted verifications: targets={report['targets_count']} "
            f"up_to_date={report['reconcile_up_to_date_count']} "
            f"written={report['written_count']} "
            f"closed={report['skipped_closed_access_count']} "
            f"not_checked={report['not_checked_count']} "
            f"refused={report['refused_count']} "
            f"errors={report['error_count']} "
            f"deferred={report['deferred_count']}"
        )
        for pid in report["deleted_papers_cleaned"]:
            print(f"  removed deleted paper artifact: {pid}")
        for rec in report["papers"]:
            pid = rec.get("paper_id") or rec.get("entry_dir")
            outcome = rec["outcome"]
            if outcome == "written":
                print(
                    f"  [written] {pid}: machine_verified={rec['machine_verified']} "
                    f"unverified={rec['unverified']} ({rec['paper_source']})"
                )
            elif outcome == "not_checked":
                kept = " (kept existing artifact)" if rec.get("preserved_existing") else ""
                print(f"  [not_checked] {pid}: {rec.get('reason')}{kept}")
            elif outcome in ("refused", "removed_on_failure"):
                errs = "; ".join(e.get("message", "") for e in (rec.get("errors") or [])[:3])
                print(f"  [{outcome}] {pid}: {errs}")
            elif outcome == "error":
                print(f"  [error] {pid}: {rec.get('error_type')}: {rec.get('message')}")
            else:
                print(f"  [{outcome}] {pid}")

    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
