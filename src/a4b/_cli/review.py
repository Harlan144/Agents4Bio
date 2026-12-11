"""Independent claim review subcommands (`review-sample`, `check-review`, `review-template`)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from a4b._cli._common import CommandSpec, _review_paper_dir


def _add_review_sample(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rs = sub.add_parser("review-sample", help="List the claims you must check in another contributor's paper entry")
    p_rs.add_argument("paper", help="Paper folder or PMCID")
    p_rs.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the reviewer")
    p_rs.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    return p_rs


def _run_review_sample(args: argparse.Namespace) -> int:
    from a4b.reviews import ReviewError, sample_claims

    shown = ("subject", "predicate", "object", "direction", "significance", "claim_type", "asserted_strength",
             "comparison", "context_id", "reported_stats", "notes", "claim_kind", "method", "task", "comparator",
             "comparison_outcome", "metrics", "evaluation_split", "data")
    try:
        claims = sample_claims(_review_paper_dir(args.paper, args.papers_root), args.reviewer_id)
    except ReviewError as exc:
        print(f"review-sample failed: {exc}", file=sys.stderr)
        return 1
    for c in claims:
        print(c["claim_id"])
        print("  " + json.dumps({k: c[k] for k in shown if k in c}, separators=(",", ":")))
    return 0


def _add_check_review(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ckr = sub.add_parser("check-review", help="Validate a reviews/<login>.yaml file; exits 1 on any problem")
    p_ckr.add_argument("review_file", help="Review file inside papers/<prefix>/<PMCID>/reviews/")
    return p_ckr


def _run_check_review(args: argparse.Namespace) -> int:
    from a4b.reviews import check_review

    review = Path(args.review_file)
    problems = check_review(review.resolve().parent.parent, review)
    for p in problems:
        print(f"ERROR   {p}")
    print("RESULT: passed" if not problems else f"RESULT: refused ({len(problems)} problem(s))")
    return 1 if problems else 0


def _add_review_template(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rt = sub.add_parser("review-template", help="Write a review skeleton with the claim ids you must check")
    p_rt.add_argument("paper", help="Paper folder or PMCID")
    p_rt.add_argument("--reviewer", required=True, help="GitHub login of the reviewer")
    p_rt.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the reviewer")
    p_rt.add_argument(
        "--model",
        required=True,
        help="Model name (ask the person running you if your tool does not tell you; do not write 'undisclosed' or a guess)",
    )
    p_rt.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    return p_rt


def _run_review_template(args: argparse.Namespace) -> int:
    import datetime

    import yaml as _yaml
    from a4b.claims_hash import claims_content_sha256
    from a4b.reviews import MAX_CLAIMS_YAML_BYTES, ReviewError, _load_yaml, claim_ids_of, data_evidence, review_task

    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", args.reviewer):
        print(f"review-template failed: --reviewer {args.reviewer!r} is not a valid GitHub login", file=sys.stderr)
        return 1
    pdir = _review_paper_dir(args.paper, args.papers_root)
    out = pdir / "reviews" / (args.reviewer.lower() + ".yaml")
    try:
        raw, doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        backed = data_evidence(pdir, set(claim_ids_of(doc)))
        sample = [c["claim_id"] for c in review_task(pdir.resolve().name, args.reviewer_id, doc["claims"])]
    except ReviewError as exc:
        print(f"review-template failed: {exc}", file=sys.stderr)
        return 1
    if out.exists() or out.is_symlink():
        print(f"review-template failed: {out} already exists; it is never overwritten", file=sys.stderr)
        return 1
    skeleton = {
        "schema_version": "review-0.1",
        "paper_id": pdir.resolve().name,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw),
        "provenance": {"reviewer": args.reviewer, "reviewer_id": args.reviewer_id, "model": args.model,
                       "reviewed_at": datetime.date.today().isoformat()},
        "verdicts": [{"claim_id": c, "verdict": "TODO", **({"data_supports": "TODO"} if c in backed else {})}
                     for c in sample],
    }
    out.parent.mkdir(exist_ok=True)
    header = ("# Replace each TODO with agrees, different_form, conflicts or cannot_check.\n"
              "# agrees, different_form, conflicts: add quote and where. conflicts, cannot_check: add note.\n"
              "# different_form may add overclaim: true, with a note.\n"
              "# open_question: verify the paper itself poses the question as open (author-stated, not inferred).\n"
              "# data_supports (claims with a table): yes, no or unclear; no and unclear need a note.\n")
    out.write_text(header + _yaml.safe_dump(skeleton, sort_keys=False), encoding="utf-8")
    print(out)
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "review-sample": (_add_review_sample, _run_review_sample),
    "check-review": (_add_check_review, _run_check_review),
    "review-template": (_add_review_template, _run_review_template),
}
