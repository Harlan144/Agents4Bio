"""Layer 7 Asymmetric Decoy-Seeded Verification Pack Generator & Scorer.

SECURITY & ANTI-GAMING REQUIREMENT:
Verification packs MUST be generated from unmerged staging submissions (`staging/<sub_id>/`)
BEFORE `claims.yaml` is merged into the public Git tree, and `claims.yaml` is never mounted
into the verifier agent's workspace. Otherwise a verifier could diff candidates against `claims.yaml`
or copy `sentence_sha256`/`short_anchor` without reading the paper.
"""

from __future__ import annotations

import copy
import hashlib
import random
import re
from pathlib import Path
from typing import Any
import yaml

from a4b.confirmations import ensure_not_self_confirmation
from a4b.grounding import MAX_ANCHOR_WORDS, sentence_sha256
from a4b.registry import Registry, find_repo_root


FLIP_PREDICATE = {
    "increases": ("decreases", "decrease"),
    "decreases": ("increases", "increase"),
    "positively_associated_with": ("negatively_associated_with", "decrease"),
    "negatively_associated_with": ("positively_associated_with", "increase"),
}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_EMPTY_SENTENCE_SHA256 = sentence_sha256("")
_NON_REUSE_ACCESS = frozenset({"closed_access", "free_to_read_no_reuse"})


def _strip_candidate_fields(cl: dict[str, Any]) -> dict[str, Any]:
    """Copy claim semantics without locators (`quote`, `sentence_sha256`, `short_anchor`)."""
    if "subject" in cl:
        return {
            "subject": copy.deepcopy(cl["subject"]),
            "predicate": cl["predicate"],
            "object": copy.deepcopy(cl["object"]),
            "direction": cl["direction"],
            "context_id": cl["context_id"],
        }
    return {
        "claim_kind": cl.get("claim_kind", "method_performance"),
        "method": copy.deepcopy(cl.get("method")),
        "comparator": copy.deepcopy(cl.get("comparator")),
        "comparison_outcome": cl.get("comparison_outcome"),
        "task": copy.deepcopy(cl.get("task")),
        "context_id": cl["context_id"],
    }


def _make_decoy_candidate(
    base: dict[str, Any],
    real_claims: list[dict[str, Any]],
    gene_pool: list[str],
    rng: random.Random,
    idx: int,
) -> dict[str, Any]:
    decoy = _strip_candidate_fields(base)
    if "predicate" in decoy:
        if idx % 2 == 0 and decoy["predicate"] in FLIP_PREDICATE:
            new_pred, new_dir = FLIP_PREDICATE[decoy["predicate"]]
            decoy["predicate"] = new_pred
            decoy["direction"] = new_dir
        elif gene_pool:
            used_ids = {c["object"]["id"] for c in real_claims if isinstance(c.get("object"), dict) and "id" in c["object"]}
            unused = [g for g in gene_pool if g not in used_ids] or gene_pool
            decoy["object"] = {"type": base["object"].get("type", "gene"), "id": rng.choice(unused)}
        return decoy
    outcome = decoy.get("comparison_outcome")
    if outcome == "outperforms":
        decoy["comparison_outcome"] = "underperforms"
    elif outcome == "underperforms":
        decoy["comparison_outcome"] = "outperforms"
    else:
        decoy["comparison_outcome"] = "outperforms"
    return decoy


def _build_verification_pack(
    staging_paper_dir: str | Path,
    seed: int = 42,
    decoy_ratio: float = 0.34,
    repo_root: Path | None = None,
    allow_public_demo: bool = False,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    pdir = Path(staging_paper_dir).resolve()
    root = find_repo_root(repo_root or pdir)
    if not allow_public_demo and (root / "papers") in pdir.parents:
        raise PermissionError(
            "Verification packs must be built from unmerged staging submissions (before claims.yaml is public), "
            "or pass allow_public_demo=True for local dry-runs."
        )

    reg = Registry.load(root)
    claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    paper_path = pdir / "paper.yaml"
    paper_doc = yaml.safe_load(paper_path.read_text(encoding="utf-8")) if paper_path.is_file() else {}
    access_status = paper_doc.get("access_status") if isinstance(paper_doc, dict) else None
    real_claims = claims_doc.get("claims", [])

    rng = random.Random(seed)
    n_decoys = max(1, round(len(real_claims) * decoy_ratio))
    gene_pool = [tid for tid, t in reg.terms.items() if t["type"] in {"gene", "protein", "phenotype"}]

    candidates: list[dict[str, Any]] = []
    answer_key: dict[str, str] = {}
    candidate_claims: dict[str, str] = {}

    raw_items: list[tuple[str, str | None, dict[str, Any]]] = []
    for cl in real_claims:
        raw_items.append(("REAL", cl["claim_id"], _strip_candidate_fields(cl)))

    for i in range(n_decoys):
        base = copy.deepcopy(real_claims[i % len(real_claims)])
        raw_items.append(("DECOY", None, _make_decoy_candidate(base, real_claims, gene_pool, rng, i)))

    rng.shuffle(raw_items)
    for idx, (truth, claim_id, item) in enumerate(raw_items, start=1):
        digest = hashlib.sha256(f"{claims_doc['paper_id']}:{idx}:{seed}".encode()).hexdigest()[:8]
        item_id = f"cand_{idx:02d}_{digest}"
        candidates.append({"candidate_id": item_id, **item})
        answer_key[item_id] = truth
        if claim_id is not None:
            candidate_claims[item_id] = claim_id

    if access_status in _NON_REUSE_ACCESS:
        instructions = (
            "Read ONLY your own lawful copy of the source paper text (claims.yaml and all locators/hashes are withheld). "
            "For each candidate statement, determine whether this paper's own experiments assert it. "
            "Respond with status='CONFIRMED' (with canonical sentence_sha256 and short_anchor <= 8 words, never quote) "
            "or status='REJECTED_NOT_ASSERTED'."
        )
    else:
        instructions = (
            "Read ONLY the trusted source paper text (claims.yaml is withheld in staging). "
            "For each candidate statement, determine whether this paper's own experiments assert it. "
            "Respond with status='CONFIRMED' (with experiment_id + quote) or status='REJECTED_NOT_ASSERTED'."
        )

    bundle: dict[str, Any] = {
        "paper_id": claims_doc["paper_id"],
        "instructions": instructions,
        "candidates": candidates,
    }
    if isinstance(access_status, str) and access_status:
        bundle["access_status"] = access_status
    return bundle, answer_key, candidate_claims


def generate_verification_pack(
    staging_paper_dir: str | Path,
    seed: int = 42,
    decoy_ratio: float = 0.34,
    repo_root: Path | None = None,
    allow_public_demo: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Strip quotes/locators from staged claims and inject synthetic decoy claims.
    Blocks generation directly from already-merged public `papers/` unless `allow_public_demo=True`.
    """
    bundle, answer_key, _ = _build_verification_pack(
        staging_paper_dir,
        seed=seed,
        decoy_ratio=decoy_ratio,
        repo_root=repo_root,
        allow_public_demo=allow_public_demo,
    )
    return bundle, answer_key


def generate_second_reader_pack(
    staging_paper_dir: str | Path,
    seed: int = 42,
    decoy_ratio: float = 0.34,
    repo_root: Path | None = None,
    allow_public_demo: bool = False,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Generate a decoy-seeded pack plus `{candidate_id: real_claim_id}` for second-reader hash scoring."""
    return _build_verification_pack(
        staging_paper_dir,
        seed=seed,
        decoy_ratio=decoy_ratio,
        repo_root=repo_root,
        allow_public_demo=allow_public_demo,
    )


def score_verification_submission(
    responses: list[dict[str, Any]],
    answer_key: dict[str, str],
    *,
    require_hash_locator: bool = False,
    expected_hashes: dict[str, str] | None = None,
    max_anchor_words: int = MAX_ANCHOR_WORDS,
) -> dict[str, Any]:
    """Score a verifier/second-reader agent's ability to confirm real claims and catch synthetic decoys."""
    by_resp = {r["candidate_id"]: r for r in responses}
    by_id = {cid: r["status"] for cid, r in by_resp.items()}
    real_ids = [cid for cid, k in answer_key.items() if k == "REAL"]
    decoy_ids = [cid for cid, k in answer_key.items() if k == "DECOY"]

    real_confirmed = sum(1 for cid in real_ids if by_id.get(cid) == "CONFIRMED")
    decoys_caught = sum(1 for cid in decoy_ids if by_id.get(cid) == "REJECTED_NOT_ASSERTED")

    locator_errors: list[str] = []
    if require_hash_locator:
        for cid, resp in by_resp.items():
            quote = resp.get("quote")
            if isinstance(quote, str) and quote.strip():
                locator_errors.append(f"{cid}: non-reuse/paywalled verification must not include quote")
            if resp.get("status") == "CONFIRMED":
                sha = (resp.get("sentence_sha256") or "").strip().lower()
                anchor = (resp.get("short_anchor") or "").strip()
                if not _HEX64_RE.fullmatch(sha) or sha == _EMPTY_SENTENCE_SHA256:
                    locator_errors.append(f"{cid}: CONFIRMED response requires valid sentence_sha256")
                if not anchor or len(anchor.split()) > max_anchor_words:
                    locator_errors.append(
                        f"{cid}: CONFIRMED response requires short_anchor with 1 to {max_anchor_words} words"
                    )

    real_recall = real_confirmed / max(len(real_ids), 1)
    decoy_catch_rate = decoys_caught / max(len(decoy_ids), 1)
    passed = (decoy_catch_rate >= 0.90) and (real_recall >= 0.80) and not locator_errors

    out: dict[str, Any] = {
        "passed": passed,
        "real_recall": round(real_recall, 3),
        "decoy_catch_rate": round(decoy_catch_rate, 3),
        "n_real": len(real_ids),
        "n_decoys": len(decoy_ids),
    }
    if require_hash_locator:
        out["locator_errors"] = locator_errors
    if expected_hashes is not None:
        matched_ids: list[str] = []
        disputed_ids: list[str] = []
        unverified_ids: list[str] = []
        for cid in real_ids:
            resp = by_resp.get(cid)
            exp = (expected_hashes.get(cid) or "").strip().lower()
            if resp is None:
                unverified_ids.append(cid)
                continue
            status = resp.get("status")
            if status == "REJECTED_NOT_ASSERTED":
                disputed_ids.append(cid)
                continue
            if status != "CONFIRMED" or not exp:
                unverified_ids.append(cid)
                continue
            given = (resp.get("sentence_sha256") or "").strip().lower()
            if given != exp:
                disputed_ids.append(cid)
            elif passed:
                matched_ids.append(cid)
            else:
                unverified_ids.append(cid)
        out["matched_ids"] = matched_ids
        out["disputed_ids"] = disputed_ids
        out["unverified_ids"] = unverified_ids
    return out


def verify_second_reader_pack_submission(
    paper_dir: str | Path,
    responses: list[dict[str, Any]],
    answer_key: dict[str, str],
    candidate_claims: dict[str, str],
    *,
    reviewer: str,
    reviewer_id: int,
    contributor_id: int | None = None,
) -> dict[str, Any]:
    """Score a decoy-seeded second-reader pack and map results to per-claim verification statuses.

    Rejects self-confirmation (`SelfConfirmationError`), enforces decoy catch threshold (`>= 0.90`)
    and non-reuse locator rules (no quotes, valid `sentence_sha256`, `short_anchor <= 8` words), and
    assigns `reader_verified` on hash matches, `disputed` on mismatches or `REJECTED_NOT_ASSERTED`,
    and `unverified` otherwise.
    """
    pdir = Path(paper_dir)
    ensure_not_self_confirmation(pdir, reviewer, reviewer_id, contributor_id=contributor_id)
    claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    paper_doc = yaml.safe_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
    paper_id = str((paper_doc or {}).get("paper_id") or pdir.name)
    sha_by_cid = {
        cl["claim_id"]: (cl.get("locator") or {}).get("sentence_sha256", "").strip().lower()
        for cl in claims_doc.get("claims", [])
        if isinstance(cl, dict) and isinstance(cl.get("claim_id"), str)
    }
    expected_hashes = {cand_id: sha_by_cid.get(cid, "") for cand_id, cid in candidate_claims.items()}
    scored = score_verification_submission(
        responses,
        answer_key,
        require_hash_locator=True,
        expected_hashes=expected_hashes,
    )
    matched = set(scored.get("matched_ids", []))
    disputed = set(scored.get("disputed_ids", []))
    statuses: dict[str, str] = {}
    for cl in claims_doc.get("claims", []):
        cid = cl["claim_id"]
        qid = cid if cid.startswith(f"{paper_id}.") else f"{paper_id}.{cid}"
        cand_id = next((k for k, v in candidate_claims.items() if v == cid), None)
        if cand_id in disputed:
            statuses[qid] = "disputed"
        elif cand_id in matched:
            statuses[qid] = "reader_verified"
        else:
            statuses[qid] = "unverified"
    unverified_ids = [qid for qid, st in statuses.items() if st == "unverified"]
    return {
        **scored,
        "verification_status": statuses,
        "unverified_count": len(unverified_ids),
        "unverified_claim_ids": unverified_ids,
    }
