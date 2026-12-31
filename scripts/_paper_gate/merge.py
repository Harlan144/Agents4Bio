"""Stdlib + git only re-verification on fresh main, squash merge, and post-merge dispatch."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from _paper_gate.common import (
    APP_BOT_EMAIL,
    APP_BOT_ID,
    APP_BOT_LOGIN,
    BATCH_MAX_PAPERS,
    BATCH_MERGE_BRANCH_PREFIX,
    CHECKER_STALE_EXACT_PATHS,
    CHECKER_STALE_PREFIXES,
    DATASET_ID_RE,
    FileClassification,
    GIT_TIMEOUT_S,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    MERGE_ATTEMPTS,
    MERGE_BASE_MODIFIED_ATTEMPTS,
    MERGE_BASE_MODIFIED_BACKOFF_S,
    MERGE_BASE_MODIFIED_TEXT,
    MERGE_RETRY_DEADLINE_S,
    MERGE_STATUS_403,
    MERGE_STATUS_ALREADY,
    MERGE_STATUS_DUP,
    MERGE_STATUS_PARTIAL,
    MERGE_STATUS_STALE,
    MERGE_VERIFY_ATTEMPTS,
    PR_SYNC_ATTEMPTS,
    SHA_RE,
    SUBMIT_BATCH_BRANCH_PREFIX,
    _HEX64_RE,
    _git,
    _is_ghost_user,
    _sanitize_merge_detail,
    compute_body_hash,
    decode_summary,
    is_submit_batch_pr,
    validate_login,
    validate_sha,
    write_github_output,
)
from _paper_gate.validation import (
    _SUBMIT_BATCH_MAX_PAPERS,
    _amendment_identity_problems,
    _amendment_main_side,
    _audit_filename_parts,
    _blind_pass_identity_problems,
    _blind_pass_main_side,
    _check_data_provenance_matches_author,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _get_contributor_lookup_memo,
    _is_approver,
    _norm_doi,
    _read_main_samples_sha256,
    _receipt_cap_problem,
    _review_identity_problems,
    _review_main_side,
    _sample_sheet_audit_main_side,
    _self_reproduction_reason,
    _validate_commits_count,
    check_batch_body_rules,
    check_batch_receipt_cap,
    check_body_rules,
    check_dataset_body_rules,
    check_paper_yaml_line_lengths,
    classify_batch_pr_files,
    classify_pr_files,
    count_receipts_by_id,
    extract_data_provenance_stdlib,
    extract_paper_ids_regex,
    extract_sample_sheet_audit_identity_stdlib,
    fetch_and_verify_batch_blobs,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main,
    format_submit_batch_attribution_trailers,
    lookup_original_contributor_id,
    parse_approval_comment,
    set_checked_claims,
    set_checked_reviews,
    verify_submit_batch_pr_commit,
)

class MainRefreshError(GateError):
    """Raised when refreshing the local main checkout fails."""


def refresh_main_checkout(repo_root: Path, remote_url: str, *, allow_local_remote: bool = False) -> None:
    """Fetch fresh refs/heads/main and detach repo_root to it before merge-time checks."""
    cmd = []
    if not allow_local_remote:
        cmd += ["-c", "protocol.file.allow=never"]
    cmd += ["fetch", "--no-tags", "--no-recurse-submodules", remote_url, "refs/heads/main"]
    proc = _git(repo_root, *cmd, check=False, no_lazy_fetch=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MainRefreshError(f"failed to refresh main checkout: {err[:300]}")
    co = _git(repo_root, "checkout", "--detach", "-q", "FETCH_HEAD", check=False)
    if co.returncode != 0:
        err = co.stderr.decode("utf-8", errors="replace").strip()
        raise MainRefreshError(f"failed to detach main checkout: {err[:300]}")


def _verify_folder_rules_on_main(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    cls: FileClassification,
    raw_blobs: dict[str, bytes],
    *,
    author_login: str,
    author_id: int,
    comment_id: int | None = None,
    owner_login: str | None = None,
    extra_repro_count: int = 0,
    is_batch_pr: bool = False,
    lookup_memo: dict[str, dict[Any, Any]] | None = None,
    expected_claims_hash: str | None = None,
    expected_reviews_hash: str | None = None,
) -> tuple[str, str, dict[str, str | None]]:
    """Re-verify one folder's main-side ownership, provenance, duplicates, slots, and caps."""
    owner = owner_login or api.repo.split("/", 1)[0]
    paper_text = raw_blobs["paper.yaml"].decode("utf-8", errors="replace")
    if cls.kind in ("new", "new_with_data", "edit"):
        line_problems = check_paper_yaml_line_lengths(paper_text)
        if line_problems:
            raise GateError(f"merge refused: {'; '.join(line_problems)}")

    head_ids = extract_paper_ids_regex(paper_text)
    memo = _get_contributor_lookup_memo(api, lookup_memo)

    if cls.kind in ("new", "new_with_data"):
        dup_problems = find_duplicate_ids_on_main(repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"))
        if dup_problems:
            raise GateError(f"merge refused: duplicate on fresh main ({'; '.join(dup_problems)})")
        if head_ids.get("contributor") != author_login:
            raise GateError("merge refused: provenance.contributor does not match PR author")
        if cls.kind == "new_with_data":
            data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Add paper and data {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} with data (PR #{pr_number})."
        else:
            title = f"Add paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "edit":
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder, memo=memo)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = extract_paper_ids_regex(main_paper_text).get("contributor")
        is_own_edit = original_contributor_id is not None and author_id == original_contributor_id
        if is_own_edit:
            if head_ids.get("contributor") != author_login:
                raise GateError("merge refused: own edit contributor does not match PR author")
            title = f"Update paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} (PR #{pr_number})."
        else:
            if is_batch_pr:
                raise GateError("merge refused: third-party suggestion edits are restricted to N = 1 pull requests")
            if head_ids.get("contributor") != main_contributor:
                raise GateError("merge refused: suggestion altered provenance.contributor")
            if event not in ("issue_comment", "workflow_dispatch") or comment_id is None:
                raise GateError("merge refused: suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            if not _is_approver(comment, owner, original_contributor_id):
                raise GateError("merge refused: approval commenter is neither original contributor nor owner")
            title = f"Update paper {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "data_add":
        paper_owner_id = lookup_original_contributor_id(api, repo_root, cls.folder, memo=memo)
        if paper_owner_id is None or author_id != paper_owner_id:
            raise GateError("merge refused: data.yaml may be added automatically only by the paper's contributor")
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        d_probs = _check_data_provenance_matches_author(
            data_prov["paper_id"],
            data_prov["contributor"],
            data_prov["contributor_id"],
            label="data.yaml",
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if d_probs:
            raise GateError(f"merge refused: {'; '.join(d_probs)}")
        title = f"Add data for {cls.pmcid} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} data.yaml (PR #{pr_number})."
    elif cls.kind == "data_edit":
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        if data_prov["paper_id"] != cls.pmcid:
            raise GateError(f"merge refused: data.yaml paper_id {data_prov['paper_id']!r} != {cls.pmcid!r}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
        if is_own_data_edit:
            if event == "issue_comment":
                raise GateError("merge refused: an own data_edit is never merged from an issue_comment event")
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Update data for {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} data.yaml (PR #{pr_number})."
        else:
            if is_batch_pr:
                raise GateError("merge refused: third-party data.yaml suggestions are restricted to N = 1 pull requests")
            same_prov = (
                data_prov["contributor_id"] == main_data_prov["contributor_id"]
                and isinstance(data_prov["contributor"], str)
                and isinstance(main_data_prov["contributor"], str)
                and data_prov["contributor"].lower() == main_data_prov["contributor"].lower()
            )
            if not same_prov:
                raise GateError("merge refused: third-party data.yaml edit altered provenance")
            if event not in ("issue_comment", "workflow_dispatch") or comment_id is None:
                raise GateError("merge refused: data.yaml suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            if not _is_approver(comment, owner, data_owner_id):
                raise GateError("merge refused: approval commenter is neither data.yaml contributor nor owner")
            title = f"Update data for {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved data.yaml suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "reproduction_add":
        repro_rel = next(iter(cls.files_by_name))
        if Path(repro_rel).stem != author_login.lower():
            raise GateError(f"merge refused: reproduction filename {repro_rel!r} does not match {author_login.lower()!r}")
        repro_prov = extract_data_provenance_stdlib(raw_blobs[repro_rel].decode("utf-8"))
        r_probs = _check_data_provenance_matches_author(
            repro_prov["paper_id"],
            repro_prov["contributor"],
            repro_prov["contributor_id"],
            label=repro_rel,
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        self_reason = _self_reproduction_reason(
            author_login,
            author_id,
            data_owner_id,
            main_data_prov["contributor"],
            main_d_uid,
        )
        if self_reason:
            raise GateError(f"merge refused: {self_reason}")
        cap_problem = _receipt_cap_problem(repo_root, author_id, extra_count=extra_repro_count)
        if cap_problem:
            raise GateError(f"merge refused: {cap_problem}")
        for rel, blob in sorted(raw_blobs.items()):
            if rel == repro_rel or not rel.startswith("reproductions/"):
                continue
            ex_prov = extract_data_provenance_stdlib(blob.decode("utf-8"))
            if ex_prov["contributor_id"] == author_id:
                raise GateError(f"merge refused: duplicate contributor_id {author_id} across reproductions/")
        title = f"Add data reproduction for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} reproduction (PR #{pr_number})."
    elif cls.kind in ("sample_sheet_audit_add", "sample_sheet_audit_update"):
        ssa_rel = next(iter(cls.files_by_name))
        file_login, file_ds = _audit_filename_parts(ssa_rel)
        if file_login != author_login.lower():
            raise GateError(f"merge refused: sample-sheet audit filename {ssa_rel!r} does not match {author_login.lower()!r}")
        try:
            ssa_text = raw_blobs[ssa_rel].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GateError(f"merge refused: {ssa_rel} is not valid UTF-8: {exc}") from exc
        ssa_ident = extract_sample_sheet_audit_identity_stdlib(ssa_text)
        ds_id = ssa_ident.get("dataset_id")
        expected_sha = ssa_ident.get("samples_sha256")
        if not isinstance(ds_id, str) or not ds_id:
            raise GateError(f"merge refused: {ssa_rel} is missing dataset_id")
        if file_ds is not None and file_ds != ds_id:
            raise GateError(f"merge refused: {ssa_rel} filename dataset_id {file_ds!r} != {ds_id!r}")
        if not isinstance(expected_sha, str) or not _HEX64_RE.fullmatch(expected_sha):
            raise GateError(f"merge refused: {ssa_rel} samples_sha256 is invalid")
        if ssa_ident.get("verdict") != "pass":
            raise GateError(f"merge refused: {ssa_rel} verdict must be 'pass', got {ssa_ident.get('verdict')!r}")
        current_sha, sha_err = _read_main_samples_sha256(repo_root, ds_id)
        if current_sha is None:
            raise GateError(f"merge refused: {sha_err}")
        if current_sha != expected_sha:
            raise GateError(
                f"merge refused: {ssa_rel} samples_sha256 {expected_sha} does not match current "
                f"datasets/{ds_id}/samples.tsv on main ({current_sha})"
            )
        main_verdict, main_reasons, _ = _sample_sheet_audit_main_side(
            api,
            repo_root,
            cls,
            author_login,
            author_id,
            dataset_id=ds_id,
            update=(cls.kind == "sample_sheet_audit_update"),
        )
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        s_probs = _check_data_provenance_matches_author(
            ssa_ident["paper_id"],
            ssa_ident["contributor"],
            ssa_ident["contributor_id"],
            label=ssa_rel,
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if s_probs:
            raise GateError(f"merge refused: {'; '.join(s_probs)}")
        if cls.kind == "sample_sheet_audit_update":
            title = f"Update sample-sheet audit for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} stale sample-sheet audit update (PR #{pr_number})."
        else:
            title = f"Add sample-sheet audit for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} sample-sheet audit (PR #{pr_number})."
    elif cls.kind in ("blind_pass_add", "review_amend", "confirmation_add", "review_add"):
        if expected_claims_hash is not None:
            set_checked_claims(expected_claims_hash)
        if expected_reviews_hash is not None:
            set_checked_reviews(expected_reviews_hash)
        try:
            if cls.kind == "blind_pass_add":
                bp_rel = next(iter(cls.files_by_name))
                if Path(bp_rel).stem != author_login.lower():
                    raise GateError(f"merge refused: blind pass filename {bp_rel!r} does not match {author_login.lower()!r}")
                main_verdict, main_reasons, _ = _blind_pass_main_side(api, repo_root, cls, author_login, author_id)
                if main_verdict != "ok":
                    raise GateError(f"merge refused: {'; '.join(main_reasons)}")
                bp_probs = _blind_pass_identity_problems(
                    raw_blobs[bp_rel].decode("utf-8"), label=bp_rel, pmcid=cls.pmcid,
                    author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
                )
                if bp_probs:
                    raise GateError(f"merge refused: {'; '.join(bp_probs)}")
                title = f"Add blind second-pass audit for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
                message = f"Automated trusted paper gate merge for {cls.pmcid} blind second-pass audit (PR #{pr_number})."
            elif cls.kind == "review_amend":
                review_rel = next(iter(cls.files_by_name))
                amend_verdict, amend_reasons = _amendment_main_side(repo_root, cls, author_id)
                if amend_verdict != "ok":
                    raise GateError(f"merge refused: {'; '.join(amend_reasons)}")
                main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id, amend=True)
                if main_verdict != "ok":
                    raise GateError(f"merge refused: {'; '.join(main_reasons)}")
                r_probs = _amendment_identity_problems(
                    (repo_root / cls.folder / review_rel).read_text(encoding="utf-8"), raw_blobs[review_rel].decode("utf-8"),
                    label=review_rel, pmcid=cls.pmcid, author_id=author_id,
                )
                if r_probs:
                    raise GateError(f"merge refused: {'; '.join(r_probs)}")
                title = f"Amend claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
                message = f"Automated trusted paper gate merge for {cls.pmcid} claim review amendment (PR #{pr_number})."
            elif cls.kind == "confirmation_add":
                conf_rel = next(iter(cls.files_by_name))
                if Path(conf_rel).stem != author_login.lower():
                    raise GateError(f"merge refused: confirmation filename {conf_rel!r} does not match {author_login.lower()!r}")
                main_verdict, main_reasons, _ = _confirmation_main_side(api, repo_root, cls, author_login, author_id)
                if main_verdict != "ok":
                    raise GateError(f"merge refused: {'; '.join(main_reasons)}")
                c_probs = _confirmation_identity_problems(
                    raw_blobs[conf_rel].decode("utf-8"), label=conf_rel, pmcid=cls.pmcid,
                    author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
                )
                if c_probs:
                    raise GateError(f"merge refused: {'; '.join(c_probs)}")
                title = f"Add second-reader confirmation for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
                message = f"Automated trusted paper gate merge for {cls.pmcid} second-reader confirmation (PR #{pr_number})."
            else:
                review_rel = next(iter(cls.files_by_name))
                if Path(review_rel).stem != author_login.lower():
                    raise GateError(f"merge refused: review filename {review_rel!r} does not match {author_login.lower()!r}")
                main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id)
                if main_verdict != "ok":
                    raise GateError(f"merge refused: {'; '.join(main_reasons)}")
                r_probs = _review_identity_problems(
                    raw_blobs[review_rel].decode("utf-8"), label=review_rel, pmcid=cls.pmcid,
                    author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
                    experiments_raw=raw_blobs.get("experiments.yaml"),
                )
                if r_probs:
                    raise GateError(f"merge refused: {'; '.join(r_probs)}")
                title = f"Add claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
                message = f"Automated trusted paper gate merge for {cls.pmcid} claim review (PR #{pr_number})."
        finally:
            if expected_claims_hash is not None:
                set_checked_claims("")
            if expected_reviews_hash is not None:
                set_checked_reviews("")
    else:
        raise GateError(f"merge refused: unsupported classification {cls.kind!r}")

    return title, message, head_ids


def _verify_for_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
    extra_repro_count: int = 0,
    verified_blobs_out: dict[str, bytes] | None = None,
) -> tuple[FileClassification, str, str, str, dict[str, str | None]]:
    """Re-verify PR, main state, ownership and approval; return (classification, title, message, clone_url, head_ids)."""
    validate_sha(checked_sha)
    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    if refresh_main:
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open":
        raise GateError(f"PR #{pr_number} is not open (state={pr.get('state')!r})")
    if pr.get("draft"):
        raise GateError(f"PR #{pr_number} is a draft")
    if (pr.get("base") or {}).get("ref") != "main":
        raise GateError(f"PR #{pr_number} base branch is not main")
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha != checked_sha:
        raise GateError(f"PR #{pr_number} head SHA changed ({head_sha} != {checked_sha})")

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
        raise GateError("PR author login or numeric id is invalid")

    commits_err = _validate_commits_count(pr)
    if commits_err:
        raise GateError(f"PR #{pr_number}: {commits_err}")

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    if cls.kind not in (
        "new",
        "edit",
        "new_with_data",
        "data_add",
        "data_edit",
        "reproduction_add",
        "review_add",
        "review_amend",
        "confirmation_add",
        "blind_pass_add",
        "sample_sheet_audit_add",
        "sample_sheet_audit_update",
        "dataset_add",
        "dataset_edit",
    ):
        raise GateError(f"merge refused: classification is {cls.kind!r} ({'; '.join(cls.reasons)})")
    if event == "issue_comment" and cls.kind in (
        "new_with_data",
        "data_add",
        "reproduction_add",
        "review_add",
        "review_amend",
        "confirmation_add",
        "blind_pass_add",
        "sample_sheet_audit_add",
        "sample_sheet_audit_update",
        "dataset_add",
        "dataset_edit",
    ):
        raise GateError(f"merge refused: {cls.kind} is never merged from an issue_comment event")
    if cls.kind in ("dataset_add", "dataset_edit"):
        body_problems = check_dataset_body_rules(pr.get("body"), cls.dataset_id)
    else:
        body_problems = check_body_rules(pr.get("body"), cls.pmcid, pr.get("title"))
    if body_problems:
        raise GateError(f"merge refused: body rules failed ({'; '.join(body_problems)})")

    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, checked_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        raise GateError(f"merge refused: blob verification failed ({'; '.join(fetch_problems)})")

    if cls.kind in ("dataset_add", "dataset_edit"):
        if not DATASET_ID_RE.fullmatch(cls.dataset_id) or ".." in cls.dataset_id:
            raise GateError(f"merge refused: unsafe dataset_id {cls.dataset_id!r}")
        if cls.kind == "dataset_edit":
            original_contributor_id = lookup_original_contributor_id(api, repo_root, f"{cls.folder}/manifest.yaml")
            if original_contributor_id is None or author_id != original_contributor_id:
                raise GateError("merge refused: dataset_edit is allowed automatically only for the dataset's contributor")
            title = f"Update declarative dataset {cls.dataset_id} (#{pr_number})"
            message = f"Automated trusted gate merge for declarative dataset update {cls.dataset_id} (PR #{pr_number})."
        else:
            title = f"Add declarative dataset {cls.dataset_id} (#{pr_number})"
            message = f"Automated trusted gate merge for declarative dataset {cls.dataset_id} (PR #{pr_number})."
        return cls, title, message, clone_url, {}

    title, message, head_ids = _verify_folder_rules_on_main(
        api,
        repo_root,
        pr_number,
        checked_sha,
        event,
        cls,
        raw_blobs,
        author_login=author_login,
        author_id=author_id,
        comment_id=comment_id,
        owner_login=owner_login,
        extra_repro_count=extra_repro_count,
    )
    if verified_blobs_out is not None:
        verified_blobs_out.clear()
        verified_blobs_out.update(raw_blobs)
    return cls, title, message, clone_url, head_ids


@dataclass
class BatchMergeVerification:
    """Result of fresh-main re-verification for a single-paper or batch merge."""

    status: str  # "ok" | "stale_checker" | "already_merged" | "empty_subset"
    clone_url: str
    current_main_sha: str
    pr: dict[str, Any] = field(default_factory=dict)
    author_login: str = ""
    author_id: int = 0
    per_folder: list[FileClassification] = field(default_factory=list)
    merge_subset: list[FileClassification] = field(default_factory=list)
    dropped_pmcids: list[str] = field(default_factory=list)
    dropped_reasons: dict[str, list[str]] = field(default_factory=dict)
    raw_blobs_by_folder: dict[str, dict[str, bytes]] = field(default_factory=dict)
    titles_by_folder: dict[str, str] = field(default_factory=dict)
    messages_by_folder: dict[str, str] = field(default_factory=dict)
    head_ids_by_folder: dict[str, dict[str, str | None]] = field(default_factory=dict)
    has_already_merged_paths: bool = False
    stale_paths: list[str] = field(default_factory=list)
    is_submit_batch: bool = False
    submit_branch: str = ""
    submit_batch_id: str = ""
    submit_uids_by_folder: dict[str, int] = field(default_factory=dict)


def _is_checker_stale_path(path: str) -> bool:
    return path in CHECKER_STALE_EXACT_PATHS or any(path.startswith(prefix) for prefix in CHECKER_STALE_PREFIXES)


def checker_paths_changed(repo_root: Path, checker_main_sha: str, current_main_sha: str) -> list[str]:
    """Return trusted checker/schema/code paths changed between `checker_main_sha` and `current_main_sha`."""
    validate_sha(checker_main_sha)
    validate_sha(current_main_sha)
    if checker_main_sha == current_main_sha:
        return []
    chk_exists = _git(repo_root, "cat-file", "-e", f"{checker_main_sha}^{{commit}}", check=False)
    cur_exists = _git(repo_root, "cat-file", "-e", f"{current_main_sha}^{{commit}}", check=False)
    if chk_exists.returncode != 0 or cur_exists.returncode != 0:
        return ["<missing_checker_main_sha>"]
    anc = _git(repo_root, "merge-base", "--is-ancestor", checker_main_sha, current_main_sha, check=False)
    if anc.returncode != 0:
        return ["<checker_history_diverged>"]
    diff_proc = _git(
        repo_root, "diff", "--no-renames", "--name-only", "-z", f"{checker_main_sha}..{current_main_sha}", check=False
    )
    if diff_proc.returncode != 0:
        return ["<checker_diff_failed>"]
    changed = [p for p in diff_proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
    return [p for p in changed if _is_checker_stale_path(p)]


def _is_trusted_bot_pr(pr: dict[str, Any], repo: str, bot_branch: str) -> bool:
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    user = pr.get("user") or {}
    uid = user.get("id")
    login = user.get("login")
    return (
        base.get("ref") == "main"
        and head.get("ref") == bot_branch
        and (head.get("repo") or {}).get("full_name") == repo
        and not isinstance(uid, bool)
        and uid == APP_BOT_ID
        and isinstance(login, str)
        and login.lower() == APP_BOT_LOGIN
        and user.get("type") == "Bot"
    )


def _verify_pr_for_merge(
    api: GitHubAPI,
    pr: dict[str, Any],
    bot_branch: str,
    commit_sha: str,
    expected_paths: set[str],
) -> int:
    """Verify Design B bot PR metadata, strict APP_BOT_ID ownership, and exact file set before merge."""
    pr_num = pr.get("number")
    if isinstance(pr_num, bool) or not isinstance(pr_num, int) or pr_num <= 0:
        raise GateError(f"invalid bot PR number: {pr_num!r}")
    if (pr.get("base") or {}).get("ref") != "main":
        raise GateError(f"bot PR #{pr_num} base is not main")
    head = pr.get("head") or {}
    if head.get("ref") != bot_branch or (head.get("repo") or {}).get("full_name") != api.repo:
        raise GateError(f"bot PR #{pr_num} head does not match {api.repo}:{bot_branch}")
    if head.get("sha") != commit_sha:
        raise GateError(f"bot PR #{pr_num} head SHA {head.get('sha')!r} != {commit_sha!r}")
    user = pr.get("user") or {}
    uid = user.get("id")
    login = user.get("login")
    if (
        isinstance(uid, bool)
        or uid != APP_BOT_ID
        or not isinstance(login, str)
        or login.lower() != APP_BOT_LOGIN
        or user.get("type") != "Bot"
    ):
        raise GateError(f"bot PR #{pr_num} author must be {APP_BOT_LOGIN} (id={APP_BOT_ID}, type=Bot)")
    files = api.list_pr_files(pr_num)
    changed_count = pr.get("changed_files")
    if isinstance(changed_count, int) and not isinstance(changed_count, bool) and len(files) != changed_count:
        raise GateError(f"bot PR #{pr_num} changed_files={changed_count} != {len(files)}")
    if not files:
        raise GateError(f"bot PR #{pr_num} has no changed files")
    actual_paths: set[str] = set()
    for f in files:
        if not isinstance(f, dict):
            raise GateError(f"bot PR #{pr_num} contains malformed file entry")
        prev = f.get("previous_filename")
        if prev:
            raise GateError(f"bot PR #{pr_num} contains unexpected rename from {prev!r}")
        fname = str(f.get("filename") or "")
        if not fname:
            raise GateError(f"bot PR #{pr_num} contains empty filename")
        actual_paths.add(fname)
    if actual_paths != expected_paths:
        raise GateError(
            f"bot PR #{pr_num} files {sorted(actual_paths)} != expected {sorted(expected_paths)}"
        )
    return pr_num


def build_index_only_commit(
    repo_root: Path,
    orig_pr: int,
    author_id: int,
    merge_subset: Sequence[FileClassification],
    raw_blobs_by_folder: dict[str, dict[str, bytes]],
    *,
    submit_batch_id: str | None = None,
    submit_uids_by_folder: dict[str, int] | None = None,
) -> tuple[str, str, set[str]]:
    """Construct a commit strictly from git index/tree objects without checking out contributor blobs."""
    if not merge_subset:
        raise GateError("cannot build index-only commit for empty merge_subset")
    if isinstance(author_id, bool) or not isinstance(author_id, int) or author_id <= 0:
        raise GateError(f"invalid author_id for attribution trailer: {author_id!r}")

    expected_blobs: dict[str, str] = {}
    for cls in merge_subset:
        raw_blobs = raw_blobs_by_folder.get(cls.folder)
        if not raw_blobs:
            raise GateError(f"missing verified blobs for {cls.folder}")
        for rel, f_info in sorted(cls.files_by_name.items()):
            path = f"{cls.folder}/{rel}"
            if rel not in raw_blobs:
                raise GateError(f"missing verified blob bytes for {path}")
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo_root), "hash-object", "-w", "--stdin"],
                    input=raw_blobs[rel],
                    capture_output=True,
                    check=False,
                    timeout=GIT_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired as exc:
                raise GateError(f"git hash-object timed out for {path} after {GIT_TIMEOUT_S}s") from exc
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise GateError(f"git hash-object failed for {path}: {err[:200]}")
            blob_sha = proc.stdout.decode("ascii", errors="replace").strip()
            if not SHA_RE.fullmatch(blob_sha):
                raise GateError(f"git hash-object returned invalid SHA for {path}: {blob_sha!r}")
            api_sha = f_info.get("sha")
            if isinstance(api_sha, str) and api_sha and blob_sha != api_sha:
                raise GateError(f"blob SHA mismatch for {path}: computed {blob_sha} != {api_sha}")
            expected_blobs[path] = blob_sha

    expected_paths = set(expected_blobs)
    n_papers = len(merge_subset)
    if submit_batch_id is not None:
        if not submit_uids_by_folder:
            raise GateError("missing submit_uids_by_folder for submit-batch partial merge commit")
        pairs: list[tuple[str, int]] = []
        for cls in merge_subset:
            if cls.folder not in submit_uids_by_folder:
                raise GateError(f"missing contributor uid for {cls.folder} in submit-batch partial merge")
            pairs.append((cls.folder, submit_uids_by_folder[cls.folder]))
        trailers = format_submit_batch_attribution_trailers(submit_batch_id, pairs)
        if n_papers == 1:
            subject = f"Add paper {merge_subset[0].pmcid}"
        else:
            subject = f"Add submit batch {submit_batch_id} ({n_papers} papers)"
        commit_msg = f"{subject}\n\n{trailers}"
    else:
        noun = "paper" if n_papers == 1 else "papers"
        commit_msg = (
            f"Automated trusted paper gate partial merge (PR #{orig_pr}, {n_papers} {noun}).\n\n"
            f"A4B-Source-PR: #{orig_pr}\n"
            f"A4B-Contributor-Id: {author_id}\n"
        )

    with tempfile.TemporaryDirectory(prefix="a4b_idx_") as tmp_dir:
        idx_env = dict(os.environ)
        idx_env["GIT_NO_LAZY_FETCH"] = "1"
        idx_env["GIT_INDEX_FILE"] = str(Path(tmp_dir) / "index")

        def _git_idx(*args: str, input_bytes: bytes | None = None, extra_env: dict[str, str] | None = None) -> bytes:
            run_env = idx_env if extra_env is None else {**idx_env, **extra_env}
            try:
                proc = subprocess.run(
                    ["git", "-C", str(repo_root), *args],
                    input=input_bytes,
                    capture_output=True,
                    check=False,
                    env=run_env,
                    timeout=GIT_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired as exc:
                sub = args[0] if args else "command"
                raise GateError(f"git {sub} timed out after {GIT_TIMEOUT_S}s") from exc
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise GateError(f"git {' '.join(args[:2])} failed: {err[:300]}")
            return proc.stdout

        _git_idx("read-tree", "HEAD")
        for path, blob_sha in sorted(expected_blobs.items()):
            _git_idx("update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{path}")
        tree_sha = _git_idx("write-tree").decode("ascii", errors="replace").strip()
        if not SHA_RE.fullmatch(tree_sha):
            raise GateError(f"git write-tree returned invalid SHA: {tree_sha!r}")

        name_only_raw = _git_idx("diff-tree", "--name-only", "-z", "-r", "HEAD", tree_sha)
        diff_paths = [p for p in name_only_raw.decode("utf-8", errors="surrogateescape").split("\0") if p]
        if set(diff_paths) != expected_paths or len(diff_paths) != len(expected_paths):
            raise GateError(
                f"index tree diff {sorted(diff_paths)} != expected merge_subset {sorted(expected_paths)}"
            )

        raw_diff = _git_idx("diff-tree", "-r", "-z", "HEAD", tree_sha)
        tokens = raw_diff.decode("utf-8", errors="surrogateescape").split("\0")
        idx_pos = 0
        while idx_pos < len(tokens):
            hdr = tokens[idx_pos]
            if not hdr:
                idx_pos += 1
                continue
            if idx_pos + 1 >= len(tokens):
                raise GateError("malformed git diff-tree -r -z output")
            d_path = tokens[idx_pos + 1]
            idx_pos += 2
            parts = hdr.lstrip(":").split()
            if len(parts) < 5 or parts[1] != "100644" or parts[4] not in ("A", "M") or d_path not in expected_paths:
                raise GateError(f"unexpected diff-tree entry {hdr!r} for {d_path!r}")

        commit_env = {
            "GIT_AUTHOR_NAME": APP_BOT_LOGIN,
            "GIT_AUTHOR_EMAIL": APP_BOT_EMAIL,
            "GIT_COMMITTER_NAME": APP_BOT_LOGIN,
            "GIT_COMMITTER_EMAIL": APP_BOT_EMAIL,
        }
        commit_sha = _git_idx(
            "commit-tree", tree_sha, "-p", "HEAD", input_bytes=commit_msg.encode("utf-8"), extra_env=commit_env
        ).decode("ascii", errors="replace").strip()
        if not SHA_RE.fullmatch(commit_sha):
            raise GateError(f"git commit-tree returned invalid SHA: {commit_sha!r}")

    return commit_sha, commit_msg, expected_paths


def _push_bot_branch(
    repo_root: Path,
    remote_url: str,
    commit_sha: str,
    bot_branch: str,
    token: str | None,
    *,
    allow_local_remote: bool = False,
) -> None:
    if not bot_branch.startswith(BATCH_MERGE_BRANCH_PREFIX):
        raise GateError(f"refusing non-bot branch push target: {bot_branch!r}")
    validate_sha(commit_sha)
    cmd = ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    if not allow_local_remote:
        cmd += ["-c", "protocol.file.allow=never"]
    cmd += ["push", "--force", remote_url, f"{commit_sha}:refs/heads/{bot_branch}"]
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    if token:
        auth_b64 = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {auth_b64}"
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False, env=env, timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise GateError(f"git push to {bot_branch} timed out after {GIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if token:
            err = err.replace(token, "<redacted>")
        raise GateError(f"git push to {bot_branch} failed ({proc.returncode}): {err[:300]}")


def _cleanup_stale_bot_pr(
    api: GitHubAPI,
    bot_branch: str,
    *,
    existing_pr: dict[str, Any] | None = None,
) -> None:
    try:
        target_pr = existing_pr if existing_pr is not None else api.find_open_pr(bot_branch)
        if target_pr is not None and _is_trusted_bot_pr(target_pr, api.repo, bot_branch):
            pr_num = target_pr.get("number")
            if isinstance(pr_num, int) and not isinstance(pr_num, bool):
                api.close_pr(pr_num)
    except GateError as exc:
        print(f"::warning::failed closing stale bot PR on {bot_branch}: {exc}", file=sys.stderr)
    try:
        api.delete_branch(bot_branch)
    except GateError as exc:
        print(f"::warning::failed deleting bot branch {bot_branch}: {exc}", file=sys.stderr)


def _verify_batch_for_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    verdict_payload: dict[str, Any],
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
    extra_repro_count: int = 0,
) -> BatchMergeVerification:
    """Re-verify PR metadata, checker freshness, kind stability, tree_ids, and fresh-main rules."""
    validate_sha(checked_sha)
    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    if refresh_main:
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)

    current_main_sha = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    if not SHA_RE.fullmatch(current_main_sha):
        raise GateError(f"invalid main HEAD SHA: {current_main_sha!r}")

    checker_main_sha = verdict_payload.get("checker_main_sha")
    if isinstance(checker_main_sha, str) and checker_main_sha:
        stale_paths = checker_paths_changed(repo_root, checker_main_sha, current_main_sha)
        if stale_paths:
            return BatchMergeVerification(
                status="stale_checker",
                clone_url=clone_url,
                current_main_sha=current_main_sha,
                stale_paths=stale_paths,
            )

    pr = api.get_pr(pr_number)
    if pr.get("state") != "open":
        raise GateError(f"PR #{pr_number} is not open (state={pr.get('state')!r})")
    if pr.get("draft"):
        raise GateError(f"PR #{pr_number} is a draft")
    if (pr.get("base") or {}).get("ref") != "main":
        raise GateError(f"PR #{pr_number} base branch is not main")
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha != checked_sha:
        raise GateError(f"PR #{pr_number} head SHA changed ({head_sha} != {checked_sha})")

    expected_body_hash = verdict_payload.get("body_hash")
    if isinstance(expected_body_hash, str) and expected_body_hash:
        live_body_hash = compute_body_hash(pr.get("body"))
        if live_body_hash != expected_body_hash:
            raise GateError(f"PR #{pr_number} body changed ({live_body_hash} != {expected_body_hash})")

    is_submit_batch = is_submit_batch_pr(pr, api.repo)
    if is_submit_batch and event == "issue_comment":
        raise GateError("merge refused: submit-batch PRs cannot be merged from issue_comment")
    submit_branch = str((pr.get("head") or {}).get("ref") or "") if is_submit_batch else ""

    user = pr.get("user") or {}
    if is_submit_batch:
        author_login = str(user.get("login") or "")
        raw_uid = user.get("id")
        if author_login.lower() != APP_BOT_LOGIN or isinstance(raw_uid, bool) or not isinstance(raw_uid, int):
            raise GateError("submit-batch PR author login or numeric id is invalid")
        author_id = raw_uid
    else:
        validated_login = validate_login(user.get("login"))
        author_id = user.get("id")
        if not validated_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
            raise GateError("PR author login or numeric id is invalid")
        author_login = validated_login

    commits_err = _validate_commits_count(pr)
    if commits_err:
        raise GateError(f"PR #{pr_number}: {commits_err}")

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    max_papers = _SUBMIT_BATCH_MAX_PAPERS if is_submit_batch else BATCH_MAX_PAPERS
    early_cls, per_folder = classify_batch_pr_files(
        files, changed_files_count, repo_root, max_papers=max_papers
    )
    if early_cls is not None:
        raise GateError(f"merge refused: classification is {early_cls.kind!r} ({'; '.join(early_cls.reasons)})")
    if is_submit_batch and any(c.kind in ("dataset_add", "dataset_edit") for c in per_folder):
        raise GateError("merge refused: submit batches only admit new paper folders ('new' or 'new_with_data')")

    is_batch_pr = len(per_folder) > 1
    has_already_merged_paths = any(bool(c.already_merged_by_name) for c in per_folder)
    all_already_merged = bool(per_folder) and all(c.kind == "already_merged" for c in per_folder)

    raw_results = verdict_payload.get("results")
    results_list = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
    expected_by_pmcid = {str(r["pmcid"]): r for r in results_list if r.get("pmcid")}
    pass_pmcids = {str(r["pmcid"]) for r in results_list if r.get("pmcid") and r.get("verdict") == "pass"}
    if not results_list and verdict_payload.get("verdict") == "merge" and len(per_folder) == 1 and per_folder[0].pmcid:
        pass_pmcids = {per_folder[0].pmcid}

    dropped_pmcids: list[str] = []
    dropped_reasons: dict[str, list[str]] = {}

    def _drop(pmcid: str, reason: str) -> None:
        if pmcid not in dropped_reasons:
            dropped_pmcids.append(pmcid)
            dropped_reasons[pmcid] = []
        dropped_reasons[pmcid].append(reason)

    body_flags: dict[str, list[str]] = (
        check_batch_body_rules(pr.get("body"), pr.get("title"), {c.pmcid for c in per_folder if c.pmcid})
        if is_batch_pr
        else {}
    )

    cls_by_pmcid = {c.pmcid: c for c in per_folder if c.pmcid}
    pass_candidates: list[FileClassification] = []
    for pmcid in sorted(pass_pmcids):
        cls = cls_by_pmcid.get(pmcid)
        if cls is None:
            _drop(pmcid, f"{pmcid}: folder missing from PR file classification on fresh main")
            continue
        if cls.kind == "already_merged":
            continue
        expected_rec = expected_by_pmcid.get(pmcid) or {}
        expected_kind = expected_rec.get("kind")
        if cls.kind in ("fail", "flag", "tooling"):
            reason = "; ".join(cls.reasons) if cls.reasons else f"re-classified as {cls.kind!r}"
            _drop(pmcid, reason)
            continue
        if isinstance(expected_kind, str) and expected_kind and cls.kind != expected_kind:
            _drop(pmcid, f"{cls.folder}: classification kind changed from {expected_kind!r} to {cls.kind!r} on fresh main")
            continue
        if event == "issue_comment" and cls.kind in (
            "new_with_data",
            "data_add",
            "reproduction_add",
            "review_add",
            "review_amend",
            "confirmation_add",
        ):
            _drop(pmcid, f"{cls.kind} is never merged from an issue_comment event")
            continue
        if is_submit_batch:
            if cls.kind not in ("new", "new_with_data"):
                _drop(cls.pmcid, f"submit batches only admit new paper folders ('new' or 'new_with_data'), got {cls.kind!r}")
                continue
            if "paper.yaml" not in cls.files_by_name or cls.files_by_name["paper.yaml"].get("status") != "added":
                _drop(cls.pmcid, f"{cls.folder}/paper.yaml must be added in a submit batch")
                continue
        if is_batch_pr:
            b_probs = body_flags.get(pmcid) or []
        else:
            b_probs = check_body_rules(pr.get("body"), cls.pmcid, pr.get("title"))
        if b_probs:
            _drop(pmcid, f"body rules failed ({'; '.join(b_probs)})")
            continue
        pass_candidates.append(cls)

    am_folders = [c for c in per_folder if c.kind == "already_merged"]
    all_api_paths = {str(f.get("filename") or "") for f in files}
    verify_classes = pass_candidates + am_folders

    raw_blobs_by_folder: dict[str, dict[str, bytes]] = {}
    per_folder_fetch_probs: dict[str, list[str]] = {}
    tree_ids_by_folder: dict[str, str] = {}
    lookup_memo = _get_contributor_lookup_memo(api)
    submit_batch_id = ""
    submit_contributors: dict[str, tuple[int, str]] = {}
    submit_folder_errors: dict[str, list[str]] = {}
    submit_uids_by_folder: dict[str, int] = {}
    if verify_classes:
        submit_info: dict[str, Any] = {}
        fetch_kwargs: dict[str, Any] = {
            "allow_local_remote": allow_local_remote,
            "all_api_paths": all_api_paths,
        }
        if is_submit_batch:
            fetch_kwargs["submit_batch_info_out"] = submit_info
        raw_blobs_by_folder, per_folder_fetch_probs, tree_ids_by_folder, global_fetch_probs = (
            fetch_and_verify_batch_blobs(
                clone_url,
                pr_number,
                checked_sha,
                verify_classes,
                repo_root,
                **fetch_kwargs,
            )
        )
        if global_fetch_probs:
            raise GateError(f"merge refused: blob verification failed ({'; '.join(global_fetch_probs)})")
        if is_submit_batch:
            sb_id, submit_contributors, submit_folder_errors, global_submit_errors = verify_submit_batch_pr_commit(
                api, pr, submit_info, {c.folder for c in per_folder}, lookup_memo
            )
            if global_submit_errors or not sb_id:
                raise GateError(f"merge refused: {'; '.join(global_submit_errors or ['invalid submit batch'])}")
            submit_batch_id = sb_id
            submit_uids_by_folder = {f: uid for f, (uid, _) in submit_contributors.items()}
        for am_cls in am_folders:
            if am_cls.folder in per_folder_fetch_probs:
                raise GateError(
                    f"merge refused: already_merged verification failed for {am_cls.folder} "
                    f"({'; '.join(per_folder_fetch_probs[am_cls.folder])})"
                )

    if all_already_merged and not dropped_pmcids:
        return BatchMergeVerification(
            status="already_merged",
            clone_url=clone_url,
            current_main_sha=current_main_sha,
            pr=pr,
            author_login=author_login,
            author_id=author_id,
            per_folder=per_folder,
            has_already_merged_paths=True,
            is_submit_batch=is_submit_batch,
            submit_branch=submit_branch,
            submit_batch_id=submit_batch_id,
            submit_uids_by_folder=submit_uids_by_folder,
        )

    eff_comment_id = comment_id if comment_id is not None else verdict_payload.get("approval_comment_id")
    if isinstance(eff_comment_id, bool) or not isinstance(eff_comment_id, int):
        eff_comment_id = None

    repro_used = 0
    prelim_subset: list[FileClassification] = []
    titles_by_folder: dict[str, str] = {}
    messages_by_folder: dict[str, str] = {}
    head_ids_by_folder: dict[str, dict[str, str | None]] = {}

    for cls in pass_candidates:
        if cls.folder in per_folder_fetch_probs:
            _drop(cls.pmcid, "; ".join(per_folder_fetch_probs[cls.folder]))
            continue
        if cls.folder in submit_folder_errors:
            _drop(cls.pmcid, "; ".join(submit_folder_errors[cls.folder]))
            continue
        if cls.folder not in raw_blobs_by_folder:
            _drop(cls.pmcid, f"missing verified blobs for {cls.folder}")
            continue
        if is_submit_batch:
            if cls.folder not in submit_contributors:
                _drop(cls.pmcid, f"missing resolved contributor for {cls.folder}")
                continue
            folder_author_id, folder_author_login = submit_contributors[cls.folder]
        else:
            folder_author_id, folder_author_login = author_id, author_login
        expected_rec = expected_by_pmcid.get(cls.pmcid) or {}
        expected_tree = expected_rec.get("tree_id")
        actual_tree = tree_ids_by_folder.get(cls.folder)
        if isinstance(expected_tree, str) and expected_tree and actual_tree != expected_tree:
            _drop(cls.pmcid, f"{cls.folder}: tree_id changed ({actual_tree} != {expected_tree})")
            continue
        expected_claims_hash = expected_rec.get("claims_hash")
        if not isinstance(expected_claims_hash, str) or not expected_claims_hash:
            expected_claims_hash = None
        expected_reviews_hash = expected_rec.get("reviews_hash")
        if not isinstance(expected_reviews_hash, str) or not expected_reviews_hash:
            expected_reviews_hash = None
        try:
            title, message, head_ids = _verify_folder_rules_on_main(
                api,
                repo_root,
                pr_number,
                checked_sha,
                event,
                cls,
                raw_blobs_by_folder[cls.folder],
                author_login=folder_author_login,
                author_id=folder_author_id,
                comment_id=eff_comment_id,
                owner_login=owner_login,
                extra_repro_count=extra_repro_count + repro_used,
                is_batch_pr=is_batch_pr,
                lookup_memo=lookup_memo,
                expected_claims_hash=expected_claims_hash,
                expected_reviews_hash=expected_reviews_hash,
            )
        except GateError as exc:
            if isinstance(exc, GitHubHTTPError) and exc.rate_limited:
                raise
            _drop(cls.pmcid, str(exc))
            continue
        if cls.kind == "reproduction_add":
            repro_used += 1
        prelim_subset.append(cls)
        titles_by_folder[cls.folder] = title
        messages_by_folder[cls.folder] = message
        head_ids_by_folder[cls.folder] = head_ids

    # Intra-subset pmid / normalized doi collision guard for new / new_with_data entries
    seen_pmids: dict[str, list[FileClassification]] = {}
    seen_dois: dict[str, list[FileClassification]] = {}
    for cls in prelim_subset:
        if cls.kind not in ("new", "new_with_data"):
            continue
        hids = head_ids_by_folder[cls.folder]
        pmid_val = hids.get("pmid")
        if isinstance(pmid_val, str) and pmid_val.strip():
            seen_pmids.setdefault(pmid_val.strip(), []).append(cls)
        doi_val = _norm_doi(hids.get("doi"))
        if doi_val:
            seen_dois.setdefault(doi_val, []).append(cls)

    colliding_pmcids: set[str] = set()
    for pmid_val, group in seen_pmids.items():
        if len(group) > 1:
            names = ", ".join(c.pmcid for c in group)
            for c in group:
                colliding_pmcids.add(c.pmcid)
                _drop(c.pmcid, f"intra-batch pmid {pmid_val} collision ({names})")
    for doi_val, group in seen_dois.items():
        if len(group) > 1:
            names = ", ".join(c.pmcid for c in group)
            for c in group:
                colliding_pmcids.add(c.pmcid)
                _drop(c.pmcid, f"intra-batch doi {doi_val} collision ({names})")

    merge_subset = [c for c in prelim_subset if c.pmcid not in colliding_pmcids]
    if not merge_subset:
        return BatchMergeVerification(
            status="empty_subset",
            clone_url=clone_url,
            current_main_sha=current_main_sha,
            pr=pr,
            author_login=author_login,
            author_id=author_id,
            per_folder=per_folder,
            merge_subset=[],
            dropped_pmcids=sorted(dropped_pmcids),
            dropped_reasons=dropped_reasons,
            has_already_merged_paths=has_already_merged_paths,
            is_submit_batch=is_submit_batch,
            submit_branch=submit_branch,
            submit_batch_id=submit_batch_id,
            submit_uids_by_folder=submit_uids_by_folder,
        )

    return BatchMergeVerification(
        status="ok",
        clone_url=clone_url,
        current_main_sha=current_main_sha,
        pr=pr,
        author_login=author_login,
        author_id=author_id,
        per_folder=per_folder,
        merge_subset=merge_subset,
        dropped_pmcids=sorted(dropped_pmcids),
        dropped_reasons=dropped_reasons,
        raw_blobs_by_folder=raw_blobs_by_folder,
        titles_by_folder=titles_by_folder,
        messages_by_folder=messages_by_folder,
        head_ids_by_folder=head_ids_by_folder,
        has_already_merged_paths=has_already_merged_paths,
        is_submit_batch=is_submit_batch,
        submit_branch=submit_branch,
        submit_batch_id=submit_batch_id,
        submit_uids_by_folder=submit_uids_by_folder,
    )


def _verify_union_post_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    merge_sha: str,
    merge_subset: Sequence[FileClassification],
    head_ids_by_folder: dict[str, dict[str, str | None]],
    pre_merge_main_sha: str,
    clone_url: str,
    *,
    allow_local_remote: bool = False,
    refresh_main: bool = False,
    post_merge_dup_check: bool | None = None,
    github_output: str | Path | None = None,
) -> None:
    """Verify merged commit touched only merge_subset paths and scan union new folders for duplicate IDs."""
    merge_commit: dict[str, Any] | None = None
    last_commit_err: GateError | None = None
    for attempt in range(2):
        try:
            merge_commit = api.get_commit(merge_sha)
            break
        except GateError as exc:
            last_commit_err = exc
            if attempt == 0:
                time.sleep(0.5)
    if merge_commit is None:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"could not fetch merge commit ({last_commit_err})"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    commit_files = merge_commit.get("files")
    if not isinstance(commit_files, list) or not commit_files:
        msg = f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: merge commit reported no files"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    allowed_paths = {str(f.get("filename") or "") for c in merge_subset for f in c.files_by_name.values()}
    touched: list[str] = []
    for f in commit_files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        if fname:
            touched.append(fname)
        prev = f.get("previous_filename")
        if isinstance(prev, str) and prev:
            touched.append(prev)
    outside = [p for p in touched if p not in allowed_paths]
    if not touched or outside:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"touched disallowed path(s) {', '.join(outside[:5]) or 'none'}"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    parents = [
        p.get("sha")
        for p in (merge_commit.get("parents") or [])
        if isinstance(p, dict) and isinstance(p.get("sha"), str)
    ]
    if parents and parents != [pre_merge_main_sha]:
        print(
            f"::warning::main moved between refresh ({pre_merge_main_sha[:12]}) and merge "
            f"({merge_sha[:12]}, parent={parents[0][:12]}); post-merge diff verified only merge_subset was touched.",
            file=sys.stderr,
        )

    new_classes = [c for c in merge_subset if c.kind in ("new", "new_with_data")]
    run_dup_check = refresh_main if post_merge_dup_check is None else post_merge_dup_check
    if run_dup_check and new_classes:
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
        exclude_set = {c.folder for c in merge_subset}
        dup_problems: list[str] = []
        for cls in new_classes:
            hids = head_ids_by_folder.get(cls.folder) or {}
            dup_problems.extend(
                find_duplicate_ids_on_main(
                    repo_root,
                    cls.pmcid,
                    hids.get("pmid"),
                    hids.get("doi"),
                    exclude_folders=exclude_set,
                )
            )
        if dup_problems:
            if github_output:
                write_github_output(
                    github_output,
                    {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_DUP,
                        "merge_detail": _sanitize_merge_detail("; ".join(dup_problems)),
                        "pages_dispatched": "false",
                    },
                )
            msg = (
                f"PR #{pr_number} WAS MERGED ({merge_sha}), but main now holds a duplicate id "
                f"({'; '.join(dup_problems)}); owner must resolve"
            )
            print(f"::error::{msg}", file=sys.stderr)
            raise GateError(msg)


def _dispatch_post_merge_workflows(
    api: GitHubAPI,
    merge_subset: Sequence[FileClassification],
) -> str:
    dispatched = "false"
    try:
        api.dispatch_pages("main")
        dispatched = "true"
    except GateError as exc:
        dispatched = "false"
        print(
            f"::warning::Pages workflow dispatch failed after merge (scheduled rebuild will recover): {exc}",
            file=sys.stderr,
        )
    tv_pmcids = sorted({c.pmcid for c in merge_subset if c.kind in ("new", "new_with_data", "edit") and c.pmcid})
    if tv_pmcids:
        try:
            api.dispatch_trusted_verifications("main", {"paper_ids": " ".join(tv_pmcids), "reconcile": "true"})
        except GateError as exc:
            print(
                f"::warning::Trusted verifications workflow dispatch failed after merge (scheduled reconcile will recover): {exc}",
                file=sys.stderr,
            )
    return dispatched


def execute_verified_batch_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    verdict_payload: dict[str, Any],
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
    initial_main_refreshed: bool = False,
    post_merge_dup_check: bool | None = None,
    github_output: str | Path | None = None,
    dispatch_after_merge: bool = True,
    extra_repro_count: int = 0,
) -> tuple[dict[str, str], BatchMergeVerification]:
    """Execute direct fast-path, Design B bot partial merge, or all-already-merged close cleanly."""
    verif = _verify_batch_for_merge(
        api,
        repo_root,
        pr_number,
        checked_sha,
        event,
        verdict_payload,
        comment_id=comment_id,
        remote_url=remote_url,
        allow_local_remote=allow_local_remote,
        owner_login=owner_login,
        refresh_main=(refresh_main and not initial_main_refreshed),
        extra_repro_count=extra_repro_count,
    )
    if verif.status == "stale_checker":
        return {
            "merged": "false",
            "merge_status": MERGE_STATUS_STALE,
            "merge_detail": _sanitize_merge_detail(
                f"checker paths updated on main ({', '.join(verif.stale_paths[:5])})"
            ),
            "pages_dispatched": "false",
        }, verif

    def _submit_pm_bot_branch(v_obj: BatchMergeVerification) -> str:
        if v_obj.is_submit_batch and v_obj.submit_batch_id:
            suffix = f"-pm-{pr_number}-{checked_sha[:8]}"
            prefix_id = v_obj.submit_batch_id[: max(1, 80 - len(suffix))]
            return f"{SUBMIT_BATCH_BRANCH_PREFIX}{prefix_id}{suffix}"
        return f"{BATCH_MERGE_BRANCH_PREFIX}{pr_number}-{checked_sha[:12]}"

    def _close_completed_submit_pr(v_obj: BatchMergeVerification) -> None:
        if not v_obj.is_submit_batch:
            return
        try:
            api.close_pr(pr_number)
        except GateError as exc:
            print(f"::warning::failed closing submit-batch PR #{pr_number}: {exc}", file=sys.stderr)
        if v_obj.submit_branch:
            try:
                api.delete_branch(v_obj.submit_branch)
            except GateError as exc:
                print(f"::warning::failed deleting submit-batch branch {v_obj.submit_branch}: {exc}", file=sys.stderr)

    has_not_checked = any(
        isinstance(r, dict) and r.get("verdict") == "not_checked"
        for r in (verdict_payload.get("results") or [])
    )

    if verif.status == "already_merged":
        bot_branch = _submit_pm_bot_branch(verif)
        if hasattr(api, "find_open_pr"):
            stale_bot_pr = api.find_open_pr(bot_branch)
            if stale_bot_pr is not None:
                _cleanup_stale_bot_pr(api, bot_branch, existing_pr=stale_bot_pr)
        api.close_pr(pr_number)
        if verif.is_submit_batch and verif.submit_branch:
            try:
                api.delete_branch(verif.submit_branch)
            except GateError as exc:
                print(f"::warning::failed deleting submit-batch branch {verif.submit_branch}: {exc}", file=sys.stderr)
        return {
            "merged": "true",
            "merge_status": MERGE_STATUS_ALREADY,
            "merged_pmcids": "",
            "dropped_pmcids": ",".join(verif.dropped_pmcids),
            "bot_pr_number": "",
            "merge_sha": "",
            "pages_dispatched": "false",
        }, verif

    if verif.status == "empty_subset":
        bot_branch = _submit_pm_bot_branch(verif)
        if hasattr(api, "find_open_pr"):
            stale_bot_pr = api.find_open_pr(bot_branch)
            if stale_bot_pr is not None:
                _cleanup_stale_bot_pr(api, bot_branch, existing_pr=stale_bot_pr)
        if verif.is_submit_batch and not has_not_checked:
            _close_completed_submit_pr(verif)
        detail_bits = [
            f"{pmcid}: {'; '.join(verif.dropped_reasons.get(pmcid) or [])}"
            for pmcid in verif.dropped_pmcids[:5]
        ]
        return {
            "merged": "false",
            "merged_pmcids": "",
            "dropped_pmcids": ",".join(verif.dropped_pmcids),
            "bot_pr_number": "",
            "merge_sha": "",
            "merge_detail": _sanitize_merge_detail("; ".join(detail_bits)),
            "pages_dispatched": "false",
        }, verif

    payload_verdict = str(verdict_payload.get("verdict") or "merge")
    use_design_b = (
        payload_verdict == "partial_merge"
        or verif.has_already_merged_paths
        or bool(verif.dropped_pmcids)
        or len(verif.merge_subset) < len(verif.per_folder)
    )

    if not use_design_b:
        merge_started = time.monotonic()
        for merge_attempt in range(1, MERGE_BASE_MODIFIED_ATTEMPTS + 1):
            if merge_attempt > 1:
                verif = _verify_batch_for_merge(
                    api,
                    repo_root,
                    pr_number,
                    checked_sha,
                    event,
                    verdict_payload,
                    comment_id=comment_id,
                    remote_url=remote_url,
                    allow_local_remote=allow_local_remote,
                    owner_login=owner_login,
                    refresh_main=refresh_main,
                    extra_repro_count=extra_repro_count,
                )
                if verif.status != "ok" or verif.has_already_merged_paths or verif.dropped_pmcids or len(verif.merge_subset) < len(verif.per_folder):
                    return execute_verified_batch_merge(
                        api,
                        repo_root,
                        pr_number,
                        checked_sha,
                        event,
                        verdict_payload,
                        comment_id=comment_id,
                        remote_url=remote_url,
                        allow_local_remote=allow_local_remote,
                        owner_login=owner_login,
                        refresh_main=refresh_main,
                        initial_main_refreshed=True,
                        post_merge_dup_check=post_merge_dup_check,
                        github_output=github_output,
                        dispatch_after_merge=dispatch_after_merge,
                        extra_repro_count=extra_repro_count,
                    )

            if verif.is_submit_batch:
                pairs = [(c.folder, verif.submit_uids_by_folder[c.folder]) for c in verif.merge_subset]
                trailers = format_submit_batch_attribution_trailers(verif.submit_batch_id, pairs)
                if len(verif.merge_subset) == 1:
                    only_cls = verif.merge_subset[0]
                    title = f"Add paper {only_cls.pmcid} (#{pr_number})"
                    message = f"Add paper {only_cls.pmcid}\n\n{trailers}"
                else:
                    title = f"Add submit batch {verif.submit_batch_id} ({len(verif.merge_subset)} papers, #{pr_number})"
                    message = f"Add submit batch {verif.submit_batch_id} ({len(verif.merge_subset)} papers)\n\n{trailers}"
            elif len(verif.merge_subset) == 1:
                only_cls = verif.merge_subset[0]
                title = verif.titles_by_folder[only_cls.folder]
                message = verif.messages_by_folder[only_cls.folder]
            else:
                pmcids_sorted = sorted(c.pmcid for c in verif.merge_subset)
                title = f"Add batch ({len(pmcids_sorted)} papers, #{pr_number})"
                message = f"Automated trusted paper gate batch merge for {', '.join(pmcids_sorted)} (PR #{pr_number})."

            pre_merge_main_sha = verif.current_main_sha
            try:
                merge_resp = api.merge_pr(pr_number, checked_sha, title, message)
                break
            except GitHubHTTPError as exc:
                if exc.status_code == 403 and not exc.rate_limited:
                    return {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_403,
                        "pages_dispatched": "false",
                    }, verif
                if (
                    exc.status_code == 405
                    and not exc.rate_limited
                    and MERGE_BASE_MODIFIED_TEXT in str(exc)
                    and refresh_main
                    and merge_attempt < MERGE_BASE_MODIFIED_ATTEMPTS
                    and time.monotonic() - merge_started < MERGE_RETRY_DEADLINE_S
                ):
                    time.sleep(MERGE_BASE_MODIFIED_BACKOFF_S * merge_attempt + (pr_number % 5) * 0.5)
                    continue
                raise

        merge_sha = merge_resp.get("sha")
        if not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
            raise GateError(f"PR #{pr_number} WAS MERGED, but merge response missing valid sha ({merge_sha!r})")
        _verify_union_post_merge(
            api,
            repo_root,
            pr_number,
            merge_sha,
            verif.merge_subset,
            verif.head_ids_by_folder,
            pre_merge_main_sha,
            verif.clone_url,
            allow_local_remote=allow_local_remote,
            refresh_main=refresh_main,
            post_merge_dup_check=post_merge_dup_check,
            github_output=github_output,
        )
        dispatched = _dispatch_post_merge_workflows(api, verif.merge_subset) if dispatch_after_merge else "false"
        if verif.is_submit_batch and verif.submit_branch:
            try:
                api.delete_branch(verif.submit_branch)
            except GateError as exc:
                print(f"::warning::failed deleting merged submit-batch branch {verif.submit_branch}: {exc}", file=sys.stderr)
        return {
            "merged": "true",
            "merge_status": "merged",
            "merged_pmcids": ",".join(sorted(c.pmcid for c in verif.merge_subset)),
            "dropped_pmcids": "",
            "bot_pr_number": "",
            "merge_sha": merge_sha,
            "pages_dispatched": dispatched,
        }, verif

    # Design B / submit-batch partial merge: zero-checkout index-only commit + bot/batch-merge-* PR
    bot_branch = _submit_pm_bot_branch(verif)
    sub_batch_id = (
        bot_branch[len(SUBMIT_BATCH_BRANCH_PREFIX) :]
        if verif.is_submit_batch and verif.submit_batch_id
        else None
    )
    bot_pr_num: int | None = None
    merge_sha = ""
    active_bot_pr: dict[str, Any] | None = None
    merge_succeeded = False

    try:
        for attempt in range(1, MERGE_ATTEMPTS + 1):
            if attempt > 1:
                verif = _verify_batch_for_merge(
                    api,
                    repo_root,
                    pr_number,
                    checked_sha,
                    event,
                    verdict_payload,
                    comment_id=comment_id,
                    remote_url=remote_url,
                    allow_local_remote=allow_local_remote,
                    owner_login=owner_login,
                    refresh_main=refresh_main,
                    extra_repro_count=extra_repro_count,
                )
                bot_branch = _submit_pm_bot_branch(verif)
                sub_batch_id = (
                    bot_branch[len(SUBMIT_BATCH_BRANCH_PREFIX) :]
                    if verif.is_submit_batch and verif.submit_batch_id
                    else None
                )
                if verif.status == "stale_checker":
                    _cleanup_stale_bot_pr(api, bot_branch, existing_pr=active_bot_pr)
                    return {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_STALE,
                        "merge_detail": _sanitize_merge_detail(
                            f"checker paths updated on main ({', '.join(verif.stale_paths[:5])})"
                        ),
                        "pages_dispatched": "false",
                    }, verif
                if verif.status == "already_merged":
                    _cleanup_stale_bot_pr(api, bot_branch, existing_pr=active_bot_pr)
                    api.close_pr(pr_number)
                    if verif.is_submit_batch and verif.submit_branch:
                        try:
                            api.delete_branch(verif.submit_branch)
                        except GateError as exc:
                            print(f"::warning::failed deleting submit-batch branch {verif.submit_branch}: {exc}", file=sys.stderr)
                    return {
                        "merged": "true",
                        "merge_status": MERGE_STATUS_ALREADY,
                        "merged_pmcids": "",
                        "dropped_pmcids": ",".join(verif.dropped_pmcids),
                        "bot_pr_number": "",
                        "merge_sha": "",
                        "pages_dispatched": "false",
                    }, verif
                if verif.status == "empty_subset":
                    _cleanup_stale_bot_pr(api, bot_branch, existing_pr=active_bot_pr)
                    if verif.is_submit_batch and not has_not_checked:
                        _close_completed_submit_pr(verif)
                    return {
                        "merged": "false",
                        "merged_pmcids": "",
                        "dropped_pmcids": ",".join(verif.dropped_pmcids),
                        "bot_pr_number": "",
                        "merge_sha": "",
                        "pages_dispatched": "false",
                    }, verif

            commit_sha, commit_msg, expected_paths = build_index_only_commit(
                repo_root,
                pr_number,
                verif.author_id,
                verif.merge_subset,
                verif.raw_blobs_by_folder,
                submit_batch_id=sub_batch_id,
                submit_uids_by_folder=verif.submit_uids_by_folder if sub_batch_id is not None else None,
            )
            _push_bot_branch(
                repo_root,
                verif.clone_url,
                commit_sha,
                bot_branch,
                getattr(api, "token", None),
                allow_local_remote=allow_local_remote,
            )

            if sub_batch_id is not None:
                bot_title = f"Trusted submit batch partial merge for PR #{pr_number} ({len(verif.merge_subset)} paper(s))"
                bot_body = (
                    f"Automated submit-batch partial merge for PR #{pr_number} (`{checked_sha[:12]}`).\n\n"
                    f"Merged PMCIDs: {', '.join(sorted(c.pmcid for c in verif.merge_subset))}"
                )
            else:
                bot_title = f"Trusted batch partial merge for PR #{pr_number} ({len(verif.merge_subset)} paper(s))"
                bot_body = (
                    f"Automated Design B partial merge for PR #{pr_number} (`{checked_sha[:12]}`).\n\n"
                    f"Merged PMCIDs: {', '.join(sorted(c.pmcid for c in verif.merge_subset))}"
                )
            bot_pr = api.find_open_pr(bot_branch)
            from_existing_pr = bot_pr is not None
            if bot_pr is None:
                bot_pr = api.create_pr(bot_branch, bot_title, bot_body)
            else:
                if not _is_trusted_bot_pr(bot_pr, api.repo, bot_branch):
                    raise GateError(f"existing open PR on {bot_branch} failed bot identity check")
                existing_num = bot_pr.get("number")
                if isinstance(existing_num, int) and not isinstance(existing_num, bool):
                    for sync_try in range(PR_SYNC_ATTEMPTS):
                        bot_pr = api.get_pr(existing_num)
                        if not _is_trusted_bot_pr(bot_pr, api.repo, bot_branch) or (bot_pr.get("head") or {}).get("sha") == commit_sha:
                            break
                        if sync_try + 1 < PR_SYNC_ATTEMPTS:
                            time.sleep(1.0)
            active_bot_pr = bot_pr

            for sync_try in range(PR_SYNC_ATTEMPTS):
                try:
                    bot_pr_num = _verify_pr_for_merge(api, bot_pr, bot_branch, commit_sha, expected_paths)
                    break
                except GateError as exc:
                    msg = str(exc)
                    sync_lag = "changed_files=" in msg or (from_existing_pr and "head SHA" in msg)
                    cur_num = bot_pr.get("number")
                    if sync_lag and isinstance(cur_num, int) and not isinstance(cur_num, bool) and sync_try + 1 < PR_SYNC_ATTEMPTS:
                        time.sleep(1.0)
                        bot_pr = api.get_pr(cur_num)
                        active_bot_pr = bot_pr
                        continue
                    raise
            assert bot_pr_num is not None

            if sub_batch_id is not None:
                if len(verif.merge_subset) == 1:
                    squash_title = f"Add paper {verif.merge_subset[0].pmcid} (#{bot_pr_num})"
                else:
                    squash_title = f"Add submit batch {sub_batch_id} ({len(verif.merge_subset)} papers, #{bot_pr_num})"
            else:
                squash_title = f"Trusted batch partial merge for PR #{pr_number} (#{bot_pr_num})"
            try:
                merge_resp = api.merge_pr(bot_pr_num, commit_sha, squash_title, commit_msg)
                merge_sha = str(merge_resp.get("sha") or "")
                merge_succeeded = True
                break
            except GitHubHTTPError as exc:
                retryable = (not exc.rate_limited) and exc.status_code in (405, 409)
                if retryable and attempt < MERGE_ATTEMPTS:
                    time.sleep(MERGE_BASE_MODIFIED_BACKOFF_S * attempt)
                    continue
                raise
    finally:
        if not merge_succeeded:
            _cleanup_stale_bot_pr(api, bot_branch, existing_pr=active_bot_pr)

    if not SHA_RE.fullmatch(merge_sha):
        raise GateError(f"bot PR #{bot_pr_num} WAS MERGED, but merge response missing valid sha ({merge_sha!r})")

    try:
        api.delete_branch(bot_branch)
    except GateError as exc:
        print(f"::warning::failed deleting merged bot branch {bot_branch}: {exc}", file=sys.stderr)

    _verify_union_post_merge(
        api,
        repo_root,
        pr_number,
        merge_sha,
        verif.merge_subset,
        verif.head_ids_by_folder,
        verif.current_main_sha,
        verif.clone_url,
        allow_local_remote=allow_local_remote,
        refresh_main=refresh_main,
        post_merge_dup_check=post_merge_dup_check,
        github_output=github_output,
    )
    dispatched = _dispatch_post_merge_workflows(api, verif.merge_subset) if dispatch_after_merge else "false"
    merged_folders = {c.folder for c in verif.merge_subset}
    remaining_unmerged = bool(verif.dropped_pmcids) or any(
        c.kind != "already_merged" and c.folder not in merged_folders
        for c in verif.per_folder
    )
    if verif.is_submit_batch:
        if not has_not_checked:
            _close_completed_submit_pr(verif)
    elif not remaining_unmerged:
        try:
            api.close_pr(pr_number)
        except GateError as exc:
            print(f"::warning::failed closing completed contributor PR #{pr_number}: {exc}", file=sys.stderr)
    return {
        "merged": "true",
        "merge_status": MERGE_STATUS_PARTIAL,
        "merged_pmcids": ",".join(sorted(c.pmcid for c in verif.merge_subset)),
        "dropped_pmcids": ",".join(verif.dropped_pmcids),
        "bot_pr_number": str(bot_pr_num),
        "merge_sha": merge_sha,
        "pages_dispatched": dispatched,
    }, verif


def enforce_merge_batch_reproduction_cap(
    repo_root: Path,
    author_id: int,
    candidates: Sequence[FileClassification],
    *,
    extra_count: int = 0,
) -> tuple[list[FileClassification], dict[str, str]]:
    """Enforce DATA_RECEIPT_CAP_PER_DAY across `merged_24h + batch_reproductions` in sorted PMCID order."""
    repro_pmcids = [c.pmcid for c in candidates if c.kind == "reproduction_add" and c.pmcid]
    if not repro_pmcids:
        return list(candidates), {}
    main_count = count_receipts_by_id(repo_root, author_id) + max(0, int(extra_count))
    _, failed_by_pmcid = check_batch_receipt_cap(repo_root, author_id, repro_pmcids, main_count=main_count)
    if not failed_by_pmcid:
        return list(candidates), {}
    kept = [c for c in candidates if not (c.kind == "reproduction_add" and c.pmcid in failed_by_pmcid)]
    return kept, failed_by_pmcid


def run_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
    github_output: str | Path | None = None,
    verdict: str | None = None,
    summary_b64: str | None = None,
    verdict_payload: dict[str, Any] | None = None,
    dispatch_after_merge: bool = True,
    extra_repro_count: int = 0,
) -> dict[str, str]:
    """Stdlib + git only merge job: re-verifies on fresh main, merges directly or via Design B, then checks duplicates."""
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")

    resolved_payload = verdict_payload
    if resolved_payload is None and summary_b64:
        resolved_payload = decode_summary(summary_b64)
    if resolved_payload is None and verdict == "partial_merge":
        raise GateError("partial_merge requires summary_b64 or verdict_payload")

    if resolved_payload is not None:
        if verdict and not resolved_payload.get("verdict"):
            resolved_payload = {**resolved_payload, "verdict": verdict}
        out, verif = execute_verified_batch_merge(
            api,
            repo_root,
            pr_number,
            checked_sha,
            event,
            resolved_payload,
            comment_id=comment_id,
            remote_url=remote_url,
            allow_local_remote=allow_local_remote,
            owner_login=owner_login,
            refresh_main=refresh_main,
            github_output=github_output,
            dispatch_after_merge=dispatch_after_merge,
            extra_repro_count=extra_repro_count,
        )
        tracker = getattr(api, "tracker", None)
        if tracker is not None:
            batch_sz = max(1, len(verif.per_folder)) if verif.per_folder else 1
            merged_cnt = len(verif.merge_subset) if out.get("merged") == "true" and out.get("merge_status") in ("merged", MERGE_STATUS_PARTIAL) else 0
            tracker.set_papers_count(batch_sz)
            if hasattr(tracker, "set_batch_telemetry"):
                tracker.set_batch_telemetry(batch_size=batch_sz, merged_count=merged_cnt)
        return out

    merge_started = time.monotonic()
    for merge_attempt in range(1, MERGE_BASE_MODIFIED_ATTEMPTS + 1):
        for _ in range(MERGE_VERIFY_ATTEMPTS):
            cls, title, message, clone_url, head_ids = _verify_for_merge(
                api, repo_root, pr_number, checked_sha, event,
                comment_id=comment_id, remote_url=remote_url, allow_local_remote=allow_local_remote,
                owner_login=owner_login, refresh_main=refresh_main,
            )
            verified_main = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
            if not refresh_main:
                break
            refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
            if _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip() == verified_main:
                break
        else:
            raise GateError(f"merge refused: main kept moving during {MERGE_VERIFY_ATTEMPTS} verification attempts")

        if cls.pmcid:
            tracker = getattr(api, "tracker", None)
            if tracker is not None:
                tracker.rekey_paper(f"PR#{pr_number}", cls.pmcid)
                tracker.set_papers_count(1)
                if hasattr(tracker, "set_batch_telemetry"):
                    tracker.set_batch_telemetry(batch_size=1)
            if hasattr(api, "set_paper_context"):
                api.set_paper_context(cls.pmcid)

        pre_merge_main_sha = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        try:
            merge_resp = api.merge_pr(pr_number, checked_sha, title, message)
            break
        except GitHubHTTPError as exc:
            if exc.status_code == 403 and not exc.rate_limited:
                print(
                    f"::warning::PR #{pr_number} merge returned HTTP 403 "
                    f"(commonly behind main across workflow changes; update branch and re-run): {exc}",
                    file=sys.stderr,
                )
                tracker = getattr(api, "tracker", None)
                if tracker is not None and hasattr(tracker, "set_batch_telemetry"):
                    tracker.set_batch_telemetry(batch_size=1, merged_count=0)
                return {"merged": "false", "merge_status": MERGE_STATUS_403, "pages_dispatched": "false"}
            if (
                exc.status_code == 405
                and not exc.rate_limited
                and MERGE_BASE_MODIFIED_TEXT in str(exc)
                and refresh_main
                and merge_attempt < MERGE_BASE_MODIFIED_ATTEMPTS
                and time.monotonic() - merge_started < MERGE_RETRY_DEADLINE_S
            ):
                print(
                    f"::warning::PR #{pr_number} merge lost a race to another merge (attempt {merge_attempt}); "
                    "re-verifying on fresh main",
                    file=sys.stderr,
                )
                time.sleep(MERGE_BASE_MODIFIED_BACKOFF_S * merge_attempt + (pr_number % 5) * 0.5)
                continue
            raise
    merge_sha = merge_resp.get("sha")
    if not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
        msg = f"PR #{pr_number} WAS MERGED, but post-merge diff check failed: merge response missing valid sha ({merge_sha!r})"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    merge_commit: dict[str, Any] | None = None
    last_commit_err: GateError | None = None
    for attempt in range(2):
        try:
            merge_commit = api.get_commit(merge_sha)
            break
        except GateError as exc:
            last_commit_err = exc
            if attempt == 0:
                time.sleep(0.5)
    if merge_commit is None:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"could not fetch merge commit ({last_commit_err})"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    commit_files = merge_commit.get("files")
    if not isinstance(commit_files, list) or not commit_files:
        msg = f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: merge commit reported no files"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    allowed_folder_paths = {str(f.get("filename") or "") for f in cls.files_by_name.values()}
    touched: list[str] = []
    for f in commit_files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        if fname:
            touched.append(fname)
        prev = f.get("previous_filename")
        if isinstance(prev, str) and prev:
            touched.append(prev)
    outside = [p for p in touched if p not in allowed_folder_paths]
    if not touched or outside:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"touched disallowed path(s) {', '.join(outside[:5]) or 'none'}"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    parents = [
        p.get("sha")
        for p in (merge_commit.get("parents") or [])
        if isinstance(p, dict) and isinstance(p.get("sha"), str)
    ]
    if parents and parents != [pre_merge_main_sha]:
        print(
            f"::warning::main moved between refresh ({pre_merge_main_sha[:12]}) and merge "
            f"({merge_sha[:12]}, parent={parents[0][:12]}); post-merge diff verified only {cls.folder} was touched.",
            file=sys.stderr,
        )

    if refresh_main and cls.kind in ("new", "new_with_data"):
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), exclude_folder=cls.folder,
        )
        if dup_problems:
            if github_output:
                write_github_output(
                    github_output,
                    {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_DUP,
                        "merge_detail": _sanitize_merge_detail("; ".join(dup_problems)),
                        "pages_dispatched": "false",
                    },
                )
            msg = (
                f"PR #{pr_number} WAS MERGED ({merge_sha}), but main now holds a duplicate id "
                f"({'; '.join(dup_problems)}); owner must resolve"
            )
            print(f"::error::{msg}", file=sys.stderr)
            raise GateError(msg)

    dispatched = "false"
    try:
        api.dispatch_pages("main")
        dispatched = "true"
    except GateError as exc:
        dispatched = "false"
        print(
            f"::warning::Pages workflow dispatch failed after merge (scheduled rebuild will recover): {exc}",
            file=sys.stderr,
        )
    if cls.kind in ("new", "new_with_data", "edit", "blind_pass_add"):
        try:
            api.dispatch_trusted_verifications("main", {"paper_ids": cls.pmcid, "reconcile": "true"})
        except GateError as exc:
            print(
                f"::warning::Trusted verifications workflow dispatch failed after merge (scheduled reconcile will recover): {exc}",
                file=sys.stderr,
            )
    tracker = getattr(api, "tracker", None)
    if tracker is not None and hasattr(tracker, "set_batch_telemetry"):
        tracker.set_batch_telemetry(batch_size=1, merged_count=1)
    return {"merged": "true", "pages_dispatched": dispatched}

