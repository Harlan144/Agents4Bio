"""Independent claim review and second-reader confirmation subcommands."""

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


def _add_confirm_sample(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cs = sub.add_parser(
        "confirm-sample",
        help="List paywalled/non-reuse claims (stripped of hashes/quotes) for a second reader to confirm",
    )
    p_cs.add_argument("paper", help="Paper folder or PMCID")
    p_cs.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the second reader")
    p_cs.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    return p_cs


def _run_confirm_sample(args: argparse.Namespace) -> int:
    from a4b.confirmations import ConfirmationError, sample_confirmation_claims

    shown = (
        "subject", "predicate", "object", "direction", "significance", "claim_type", "asserted_strength",
        "comparison", "context_id", "reported_stats", "notes", "claim_kind", "method", "task", "comparator",
        "comparison_outcome", "metrics", "evaluation_split", "locator",
    )
    try:
        claims = sample_confirmation_claims(_review_paper_dir(args.paper, args.papers_root), args.reviewer_id)
    except ConfirmationError as exc:
        print(f"confirm-sample failed: {exc}", file=sys.stderr)
        return 1
    for c in claims:
        print(c["claim_id"])
        print("  " + json.dumps({k: c[k] for k in shown if k in c}, separators=(",", ":")))
    return 0


def _add_confirm_template(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ct = sub.add_parser(
        "confirm-template",
        help="Write a second-reader hash confirmation skeleton in confirmations/<login>.yaml",
    )
    p_ct.add_argument("paper", help="Paper folder or PMCID")
    p_ct.add_argument("--reviewer", required=True, help="GitHub login of the second reader")
    p_ct.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the second reader")
    p_ct.add_argument(
        "--model",
        required=True,
        help="Model name (ask the person running you if your tool does not tell you; do not write 'undisclosed' or a guess)",
    )
    p_ct.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    return p_ct


def _run_confirm_template(args: argparse.Namespace) -> int:
    import datetime

    import yaml as _yaml
    from a4b._common import write_bytes_new
    from a4b.claims_hash import claims_content_sha256
    from a4b.confirmations import (
        CONFIRMATION_SCHEMA_VERSION,
        CONFIRMATIONS_DIRNAME,
        MAX_CLAIMS_YAML_BYTES,
        MAX_PAPER_YAML_BYTES,
        ConfirmationError,
        _claim_ids_of,
        _load_yaml,
        confirmation_task,
        ensure_not_self_confirmation,
    )

    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", args.reviewer):
        print(f"confirm-template failed: --reviewer {args.reviewer!r} is not a valid GitHub login", file=sys.stderr)
        return 1
    pdir = _review_paper_dir(args.paper, args.papers_root)
    cdir = pdir / CONFIRMATIONS_DIRNAME
    if cdir.is_symlink() or (cdir.exists() and not cdir.is_dir()):
        print(f"confirm-template failed: {cdir} must be a regular directory", file=sys.stderr)
        return 1
    try:
        ensure_not_self_confirmation(pdir, args.reviewer, args.reviewer_id)
        raw, doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
        _claim_ids_of(doc)
        _, paper_doc = _load_yaml(pdir / "paper.yaml", MAX_PAPER_YAML_BYTES)
        paper_id = str((paper_doc or {}).get("paper_id") or pdir.resolve().name)
        sample = [c["claim_id"] for c in confirmation_task(paper_id, args.reviewer_id, doc["claims"])]
    except ConfirmationError as exc:
        print(f"confirm-template failed: {exc}", file=sys.stderr)
        return 1
    out = cdir / (args.reviewer.lower() + ".yaml")
    if out.exists() or out.is_symlink():
        print(f"confirm-template failed: {out} already exists; it is never overwritten", file=sys.stderr)
        return 1
    skeleton = {
        "schema_version": CONFIRMATION_SCHEMA_VERSION,
        "paper_id": paper_id,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw),
        "provenance": {
            "reviewer": args.reviewer,
            "reviewer_id": args.reviewer_id,
            "model": args.model,
            "confirmed_at": datetime.date.today().isoformat(),
        },
        "confirmations": [
            {
                "claim_id": c,
                "status": "confirmed",
                "sentence_sha256": "TODO",
                "short_anchor": "TODO",
            }
            for c in sample
        ],
    }
    cdir.mkdir(exist_ok=True)
    if cdir.is_symlink():
        print(f"confirm-template failed: {cdir} must not be a symbolic link", file=sys.stderr)
        return 1
    header = (
        "# For each claim asserted by the paper, compute canonical sentence_sha256 + short_anchor (<= 8 words).\n"
        "# For any decoy/unasserted claim, set status: rejected_not_asserted, remove sentence_sha256/short_anchor, and add note.\n"
        "# Never store a quote.\n"
    )
    write_bytes_new(out, (header + _yaml.safe_dump(skeleton, sort_keys=False)).encode("utf-8"))
    print(out)
    return 0


def _add_check_confirmation(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cc = sub.add_parser(
        "check-confirmation",
        help="Validate a confirmations/<login>.yaml file; exits 1 on any problem",
    )
    p_cc.add_argument("confirmation_file", help="Confirmation file inside papers/<prefix>/<PMCID>/confirmations/")
    p_cc.add_argument("--contributor-id", type=int, default=None, help="Optional numeric GitHub ID of the paper author")
    p_cc.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_cc


def _run_check_confirmation(args: argparse.Namespace) -> int:
    from a4b.confirmations import check_confirmation, entry_confirmation_verdicts
    from a4b.verification import derive_claim_verification_status, unverified_claim_ids

    conf_path = Path(args.confirmation_file)
    paper_dir = conf_path.resolve().parent.parent
    problems = check_confirmation(paper_dir, conf_path, contributor_id=args.contributor_id)
    statuses: dict[str, str] = {}
    uv_ids: list[str] = []
    if not problems:
        import yaml as _yaml
        from a4b.schema_v02 import qualified_id

        verdicts, v_errs = entry_confirmation_verdicts(paper_dir, contributor_id=args.contributor_id)
        problems.extend(v_errs)
        if not problems:
            cdoc = _yaml.safe_load((paper_dir / "claims.yaml").read_text(encoding="utf-8"))
            pdoc = _yaml.safe_load((paper_dir / "paper.yaml").read_text(encoding="utf-8"))
            pid = str((pdoc or {}).get("paper_id") or paper_dir.name)
            for cl in cdoc.get("claims") or []:
                qid = qualified_id(pid, cl["claim_id"])
                statuses[qid] = derive_claim_verification_status(
                    machine_verified=False,
                    verdicts=verdicts.get(qid, []),
                )
            uv_ids = unverified_claim_ids(statuses)
    if args.json:
        print(
            json.dumps(
                {
                    "result": "passed" if not problems else "refused",
                    "errors": problems,
                    "verification_status": statuses,
                    "unverified_count": len(uv_ids),
                    "unverified_claim_ids": uv_ids,
                },
                indent=2,
            )
        )
    else:
        for p in problems:
            print(f"ERROR   {p}")
        if not problems and uv_ids:
            print(f"NOTE    {len(uv_ids)} unverified claim(s): {', '.join(uv_ids)}")
        print("RESULT: passed" if not problems else f"RESULT: refused ({len(problems)} problem(s))")
    return 1 if problems else 0


def _add_confirm_claim(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cmf = sub.add_parser(
        "confirm-claim",
        help="Record a second-reader normalized sentence_sha256 + short_anchor for one claim in confirmations/<login>.yaml",
    )
    p_cmf.add_argument("paper", help="Paper folder or PMCID")
    p_cmf.add_argument("--claim-id", required=True, help="Claim ID (or decoy ID from confirm-sample)")
    p_cmf.add_argument("--reviewer", required=True, help="GitHub login of the second reader")
    p_cmf.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the second reader")
    p_cmf.add_argument("--model", required=True, help="Model identifier")
    p_cmf.add_argument("--sentence", default=None, help="Raw sentence copied from PDF or HTML (normalized canonically)")
    p_cmf.add_argument("--sentence-stdin", action="store_true", help="Read raw sentence from standard input")
    p_cmf.add_argument("--sentence-sha256", default=None, help="Precomputed canonical sentence_sha256")
    p_cmf.add_argument("--short-anchor", default=None, help="Short anchor (at most 8 words)")
    p_cmf.add_argument(
        "--status",
        choices=["confirmed", "rejected_not_asserted", "cannot_check"],
        default="confirmed",
        help="Confirmation outcome for this claim",
    )
    p_cmf.add_argument("--note", default=None, help="Required note for rejected_not_asserted / cannot_check")
    p_cmf.add_argument("--section", default=None, help="Optional section label")
    p_cmf.add_argument("--contributor-id", type=int, default=None, help="Optional numeric GitHub ID of the paper author")
    p_cmf.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")
    p_cmf.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_cmf


def _run_confirm_claim(args: argparse.Namespace) -> int:
    import yaml as _yaml
    from a4b.confirmations import (
        CONFIRMATIONS_DIRNAME,
        MAX_CONFIRMATION_YAML_BYTES,
        ConfirmationError,
        _load_yaml,
        build_confirmation_record,
        entry_confirmation_verdicts,
        write_confirmation_record,
    )
    from a4b.schema_v02 import qualified_id
    from a4b.verification import derive_claim_verification_status, unverified_claim_ids

    pdir = _review_paper_dir(args.paper, args.papers_root)
    sent = args.sentence
    if args.sentence_stdin:
        sent = sys.stdin.read()
    new_item: dict[str, object] = {"claim_id": args.claim_id, "status": args.status}
    if args.status == "confirmed":
        if sent is not None:
            new_item["sentence"] = sent
            if args.short_anchor:
                new_item["short_anchor"] = args.short_anchor
        else:
            new_item["sentence_sha256"] = args.sentence_sha256
            new_item["short_anchor"] = args.short_anchor
    else:
        new_item["note"] = args.note
    if args.section:
        new_item["section"] = args.section
    if args.note and args.status == "confirmed":
        new_item["note"] = args.note

    cdir = pdir / CONFIRMATIONS_DIRNAME
    dest = cdir / (args.reviewer.lower() + ".yaml")
    items: list[dict[str, object]] = []
    overwrite = False
    try:
        if cdir.is_symlink() or (cdir.exists() and not cdir.is_dir()):
            raise ConfirmationError(f"{cdir}: confirmations directory must be a regular directory")
        if dest.is_symlink():
            raise ConfirmationError(f"{dest}: confirmation file must not be a symbolic link")
        if dest.exists():
            overwrite = True
            _, existing = _load_yaml(dest, MAX_CONFIRMATION_YAML_BYTES)
            for old_item in (existing.get("confirmations") if isinstance(existing, dict) else []) or []:
                if not isinstance(old_item, dict):
                    continue
                if old_item.get("claim_id") == args.claim_id:
                    continue
                if old_item.get("sentence_sha256") == "TODO" or old_item.get("short_anchor") == "TODO":
                    continue
                items.append(old_item)
        items.append(new_item)
        doc = build_confirmation_record(
            pdir,
            reviewer=args.reviewer,
            reviewer_id=args.reviewer_id,
            model=args.model,
            items=items,  # type: ignore[arg-type]
            contributor_id=args.contributor_id,
        )
        out_path = write_confirmation_record(
            pdir,
            doc,
            contributor_id=args.contributor_id,
            require_task_coverage=False,
            overwrite=overwrite,
        )
        verdicts, errs = entry_confirmation_verdicts(
            pdir, contributor_id=args.contributor_id, require_task_coverage=False
        )
        if errs:
            raise ConfirmationError("; ".join(errs))
        cdoc = _yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
        pdoc = _yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
        pid = str((pdoc or {}).get("paper_id") or pdir.name)
        statuses = {
            qualified_id(pid, cl["claim_id"]): derive_claim_verification_status(
                machine_verified=False,
                verdicts=verdicts.get(qualified_id(pid, cl["claim_id"]), []),
            )
            for cl in (cdoc.get("claims") or [])
        }
        uv_ids = unverified_claim_ids(statuses)
    except ConfirmationError as exc:
        if args.json:
            print(json.dumps({"result": "refused", "errors": [str(exc)]}, indent=2))
        else:
            print(f"confirm-claim refused: {exc}", file=sys.stderr)
        return 1
    payload = {
        "result": "recorded",
        "path": str(out_path),
        "verification_status": statuses,
        "unverified_count": len(uv_ids),
        "unverified_claim_ids": uv_ids,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(out_path)
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "review-sample": (_add_review_sample, _run_review_sample),
    "check-review": (_add_check_review, _run_check_review),
    "review-template": (_add_review_template, _run_review_template),
    "confirm-sample": (_add_confirm_sample, _run_confirm_sample),
    "confirm-template": (_add_confirm_template, _run_confirm_template),
    "check-confirmation": (_add_check_confirmation, _run_check_confirmation),
    "confirm-claim": (_add_confirm_claim, _run_confirm_claim),
}
