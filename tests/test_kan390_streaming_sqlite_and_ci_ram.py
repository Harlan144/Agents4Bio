"""KAN-390: streaming post-processing / SQLite release byte-identical parity and bounded CI tests."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b import map_sqlite as ms  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.map_postprocess import iter_postprocess_layers, postprocess_claims_map  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import qualified_id, validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from a4b.verification import DEFAULT_VERIFICATION_STATUS, verification_label  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
HUMAN = "NCBITaxon:9606"
FIXED_BUILT_AT = "2026-12-20T00:00:00Z"
FIXED_COMMIT = "1234567"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan390_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_rich_fixture(papers_root: Path) -> None:
    """Create a multi-paper corpus exercising L1, L2, L3, form discordance, concept_groups, unresolved, MP, and 2-paper edges."""
    specs = [
        (
            "PMC0003901",
            "alice_gh",
            [
                {
                    "claim_id": "c01",
                    "subject": {"kind": "rna", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                    "predicate": "differs_between",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "RNA increases in condition A."},
                },
                {
                    "claim_id": "c02",
                    "subject": {
                        "kind": "protein",
                        "label": "SYNTH_GENE_A",
                        "id": SYNTH_GENE_A,
                        "form": {"modifications": [{"type": "phosphorylation", "residue": "S", "position": 473}]},
                    },
                    "predicate": "differs_between",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "decrease",
                    "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Phospho protein decreases in condition A."},
                },
                {
                    "claim_id": "c03",
                    "subject": {"kind": "pathway_or_process", "label": "oxidative stress response"},
                    "predicate": "associated_with",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "not_stated",
                    "comparison": {"type": "continuous"},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Oxidative stress response associates with condition A."},
                },
                {
                    "claim_id": "c04",
                    "claim_kind": "method_performance",
                    "method": {"kind": "method", "label": "Kan390Model", "version": "1.0"},
                    "comparator": {"kind": "method", "label": "Baseline"},
                    "comparison_outcome": "outperforms",
                    "task": {
                        "label": "disease classification",
                        "target_entity": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    },
                    "metrics": [
                        {
                            "name": "AUROC",
                            "higher_is_better": True,
                            "method_value": 0.90,
                            "comparator_value": 0.78,
                            "delta": 0.12,
                        }
                    ],
                    "significance": "significant",
                    "evaluation_split": "held_out_external",
                    "is_authors_own_method": True,
                    "context_id": "ctx1",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Kan390Model outperformed Baseline."},
                },
            ],
        ),
        (
            "PMC0003902",
            "bob_gh",
            [
                {
                    "claim_id": "c01",
                    "subject": {"kind": "rna", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                    "predicate": "differs_between",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "increase",
                    "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Independent paper replicates RNA increase."},
                },
                {
                    "claim_id": "c02",
                    "subject": {"kind": "gene", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
                    "predicate": "differs_between",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "decrease",
                    "comparison": {"type": "two_group", "comparator": {"label": "control"}},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Gene-level discordant claim."},
                },
                {
                    "claim_id": "c03",
                    "subject": {"kind": "measured_outcome", "label": "oxidative stress response"},
                    "predicate": "associated_with",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "not_stated",
                    "comparison": {"type": "continuous"},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Oxidative stress response outcome."},
                },
            ],
        ),
        (
            "PMC0003903",
            "carol_gh",
            [
                {
                    "claim_id": "c01",
                    "subject": {
                        "action": "knockdown",
                        "entity": {"kind": "gene", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B},
                    },
                    "predicate": "decreases",
                    "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
                    "direction": "decrease",
                    "comparison": {"type": "two_group", "comparator": {"label": "vehicle"}},
                    "context_id": "ctx1",
                    "significance": "significant",
                    "claim_type": "qualitative_result",
                    "asserted_strength": "causal",
                    "author_certainty": "demonstrated",
                    "backed_by": ["exp1"],
                    "rests_on": "text",
                    "locator": {"section": "Results", "quote": "Inhibiting SYNTH_GENE_B decreases condition A."},
                },
            ],
        ),
    ]

    for idx, (pid, contrib, claims) in enumerate(specs, start=1):
        dest = papers_root / pid[:7] / pid
        dest.mkdir(parents=True, exist_ok=True)
        head = {"schema_version": "0.3", "paper_id": pid}
        paper_doc = {
            **head,
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "kind": "research",
            "pmid": f"8888000{idx}",
            "pmcid": pid,
            "doi": f"10.1234/kan390.{pid.lower()}",
            "title": f"KAN-390 synthetic study {pid}",
            "year": 2026,
            "journal": "Journal of Synthetic Tests",
            "access_status": "open_access_reuse",
            "license": "CC-BY-4.0",
            "retracted": False,
            "provenance": {"contributor": contrib, "agent": "test-agent", "model": "test-model"},
        }
        contexts = [
            {
                "context_id": "ctx1",
                "taxon": HUMAN,
                "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ]
        experiments = [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:KAN390_ASSAY",
                "design": "cross_sectional",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ]
        (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
        (dest / "experiments.yaml").write_text(
            yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
            encoding="utf-8",
        )
        (dest / "claims.yaml").write_text(
            yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
            encoding="utf-8",
        )


def _legacy_build_sqlite_bytes(
    exp_dir: Path,
    papers_root: Path,
    reg: Registry,
) -> tuple[str, str]:
    """Reference SQLite + gzip SHA-256 built via the original monolithic postprocess_claims_map path."""
    index_doc = json.loads((exp_dir / "index.json").read_text(encoding="utf-8"))
    cm_doc = json.loads((exp_dir / index_doc["claims_map"]).read_text(encoding="utf-8"))
    disease_docs = [json.loads((exp_dir / item["file"]).read_text(encoding="utf-8")) for item in index_doc["diseases"]]
    contrib_by_pid: dict[str, dict[str, Any]] = {}
    contrib_doc = json.loads((exp_dir / index_doc["contributors"]).read_text(encoding="utf-8"))
    for prof in contrib_doc["contributors"]:
        for entry in prof["entries"]:
            contrib_by_pid[entry["paper_id"]] = {"contributor": prof["contributor"], "entry_rel": entry.get("entry_rel")}

    papers_by_id: dict[str, dict[str, Any]] = {}
    for d_doc in disease_docs:
        for p in d_doc["papers"]:
            papers_by_id.setdefault(str(p["paper_id"]), dict(p))
    excluded_folders = {item["folder"] for item in index_doc.get("excluded_entries") or [] if isinstance(item, dict)}
    extras_by_pid = ms._read_paper_extras(papers_root, set(papers_by_id), excluded_folders=excluded_folders)
    licence_table = ms._open_core_sources(REPO_ROOT)
    resolved_statuses = ms.resolve_papers_verification_statuses(papers_root, None, repo_root=REPO_ROOT)
    claim_feed_meta = ms._read_claim_feed_meta_from_papers_root(papers_root, set(papers_by_id), excluded_folders=excluded_folders)

    paper_rows = []
    for pid in sorted(papers_by_id):
        p = papers_by_id[pid]
        ext = extras_by_pid.get(pid, {})
        c_info = contrib_by_pid.get(pid, {})
        handle = p.get("contributor") if p.get("contributor") is not None else c_info.get("contributor")
        entry_rel = p.get("entry_rel") or c_info.get("entry_rel")
        added_at = ms._resolve_paper_added_at(
            paper_id=pid,
            year=p.get("year"),
            entry_rel=entry_rel,
            paper_dir_rel=None,
            git_timestamps={},
            built_at_iso=FIXED_BUILT_AT,
        )
        paper_rows.append(
            (
                pid,
                str(p["title"]),
                p.get("journal"),
                p.get("year"),
                ext.get("doi"),
                ext.get("pmid"),
                ext.get("pmcid") or pid,
                p.get("url"),
                ext.get("schema_version"),
                ext.get("access_status"),
                ext.get("license") or p.get("licence"),
                1 if p.get("retracted") else 0,
                handle,
                entry_rel,
                int(p["claims_in_paper"]),
                added_at,
            )
        )

    node_rows = []
    node_reg_by_id: dict[str, str | None] = {}
    for n in sorted(cm_doc["nodes"], key=lambda item: item["id"]):
        has_reg = bool(n["has_registry_id"])
        raw_key = str(n["key"])
        if has_reg and str(n["id"]).startswith("perturbation:") and " " in raw_key:
            target_part = raw_key.split(" ", 1)[1]
            reg_id = target_part.split(":", 1)[1] if ":" in target_part else target_part
        else:
            reg_id = raw_key if has_reg else None
        node_reg_by_id[str(n["id"])] = reg_id
        term = reg.get(reg_id) if reg_id else None
        node_rows.append(
            (
                str(n["id"]),
                reg_id,
                str(n["label"]),
                str(n["kind"]),
                str(n["kind_label"]),
                ms._namespace_for_registry_id(reg_id),
                term.get("taxon") if term else None,
                1 if has_reg else 0,
                int(n["n_claims"]),
                int(n["n_papers"]),
                term.get("source") if term else None,
                term.get("type") if term else None,
            )
        )

    link_rows = []
    claim_rows = []
    claim_disease_pairs: set[tuple[str, str]] = set()
    for idx, lk in enumerate(sorted(cm_doc["links"], key=lambda lk: lk["key"]), start=1):
        directions = list(lk["directions"])
        consensus = directions[0] if lk["directions_agree"] else "disagree"
        ctx = lk["context"] if isinstance(lk["context"], dict) else {}
        ctx_json = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
        supporting = [
            str(p["paper_id"])
            for p in lk["papers"]
            if any(not (isinstance(c, dict) and c.get("claim_type") == "open_question") for c in p.get("claims") or ())
        ]
        link_rows.append(
            (
                idx,
                str(lk["key"]),
                str(lk["source"]),
                str(lk["target"]),
                1 if lk["directed"] else 0,
                str(lk["predicate_family"]),
                str(lk["predicate_family_label"]),
                str(lk["status"]),
                str(consensus),
                1 if lk["directions_agree"] else 0,
                json.dumps(directions, ensure_ascii=False),
                str(lk["independence_rule"]),
                int(lk["n_claims"]),
                int(lk["n_papers"]),
                json.dumps(supporting, ensure_ascii=False),
                ctx_json,
            )
        )
        taxon = ctx.get("taxon") if isinstance(ctx.get("taxon"), str) else None
        disease_vals = ms._ctx_list(ctx, "disease")
        diseases_ctx = ", ".join(disease_vals) or None
        tissues_ctx = ", ".join(ms._ctx_list(ctx, "anatomy")) or None
        cells_ctx = ", ".join(ms._ctx_list(ctx, "cell_type")) or None
        for p in lk["papers"]:
            pid = str(p["paper_id"])
            ds_json = json.dumps(p["dataset_ids"], ensure_ascii=False) if p["dataset_ids"] is not None else None
            for cl in p["claims"]:
                cid = str(cl["claim_id"])
                vstat = str(
                    cl.get("verification_status")
                    or resolved_statuses.get(qualified_id(pid, cid), resolved_statuses.get(cid, DEFAULT_VERIFICATION_STATUS))
                )
                vlabel = str(cl.get("verification_status_label") or verification_label(vstat))
                loc_sec, loc_fig, study_design = claim_feed_meta.get(cid, (None, None, None))
                claim_rows.append(
                    (
                        cid,
                        pid,
                        "biological",
                        str(cl.get("claim_type") or "finding"),
                        str(lk["source"]),
                        str(cl["predicate"]),
                        str(cl["predicate_label"]),
                        str(lk["predicate_family"]),
                        str(cl["direction"]),
                        str(cl["direction_label"]),
                        str(lk["target"]),
                        cl.get("significance"),
                        str(cl["significance_label"]),
                        str(lk["key"]),
                        taxon,
                        diseases_ctx,
                        tissues_ctx,
                        cells_ctx,
                        ctx_json,
                        ds_json,
                        None,
                        vstat,
                        vlabel,
                        loc_sec,
                        loc_fig,
                        study_design,
                    )
                )
                for end_id in (str(lk["source"]), str(lk["target"])):
                    end_reg = node_reg_by_id.get(end_id)
                    if end_reg and ms._MONDO_ID_RE.fullmatch(end_reg):
                        claim_disease_pairs.add((cid, end_reg))
                for d_ctx in disease_vals:
                    if ms._MONDO_ID_RE.fullmatch(d_ctx):
                        claim_disease_pairs.add((cid, d_ctx))
    claim_rows.sort(key=lambda r: r[0])
    claim_disease_rows = sorted(claim_disease_pairs)

    mp_rows = ms._read_method_perf_rows_from_papers_root(
        papers_root, set(papers_by_id), excluded_folders=excluded_folders, claim_statuses=resolved_statuses
    )
    mp_rows.sort(key=lambda r: r[0])

    ot_candidates = []
    for d_doc in disease_docs:
        did = str(d_doc["disease"]["id"])
        dname = str(d_doc["disease"]["name"])
        for g in d_doc.get("genes") or []:
            if not g.get("in_open_sources"):
                continue
            for src in g.get("sources") or []:
                ms._require_open_core_source(str(src["source"]), src.get("layer"), licence_table, did)
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "gene",
                        str(g["gene_id"]),
                        str(g["symbol"]),
                        None,
                        src.get("relationship_type") or "associated_with_disease",
                        str(src["source"]),
                        str(src["source_name"]),
                        str(src["licence"]),
                        ms.OPEN_CORE_LAYER,
                        float(src["score"]) if src.get("score") is not None else None,
                        src.get("release"),
                        int(g["rank"]) if g.get("rank") is not None else None,
                    )
                )
        for d in d_doc.get("drugs") or []:
            if not d.get("in_open_sources"):
                continue
            for dl in d.get("disease_links") or []:
                ms._require_open_core_source(str(dl["source"]), dl.get("layer"), licence_table, did)
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "drug",
                        str(d["drug_id"]),
                        str(d["name"]),
                        None,
                        "drug_disease",
                        str(dl["source"]),
                        str(dl["source_name"]),
                        str(dl["licence"]),
                        ms.OPEN_CORE_LAYER,
                        None,
                        None,
                        None,
                    )
                )
            for tgt in d.get("targets") or []:
                ms._require_open_core_source(str(tgt["source"]), tgt.get("layer"), licence_table, did)
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "drug_target",
                        str(d["drug_id"]),
                        str(d["name"]),
                        str(tgt["gene_id"]),
                        str(tgt.get("action") or "target"),
                        str(tgt["source"]),
                        str(tgt["source_name"]),
                        str(tgt["licence"]),
                        ms.OPEN_CORE_LAYER,
                        None,
                        None,
                        None,
                    )
                )
    ot_candidates.sort(key=lambda r: (r[0], r[2], r[3], r[5] or "", r[6] or "", r[7]))
    ot_rows = [(idx, *cand) for idx, cand in enumerate(ot_candidates, start=1)]

    postproc = postprocess_claims_map(
        cm_doc,
        reg=reg,
        repo_root=REPO_ROOT,
        papers_root=papers_root,
        allowed_paper_ids=set(papers_by_id),
        excluded_folders=excluded_folders,
    )
    node_cluster_rows = []
    node_cluster_member_rows = []
    for layer_name in ("L1", "L2", "L2_ortholog"):
        ld = postproc["layers"][layer_name]
        for nc in ld["node_clusters"]:
            node_cluster_rows.append(
                (str(nc["cluster_id"]), str(nc["layer"]), str(nc["canonical_label"]), str(nc["registry_id"]) if nc.get("registry_id") is not None else None, int(nc["member_count"]), int(nc["paper_count"]))
            )
        for m_row in ld["node_cluster_members"]:
            node_cluster_member_rows.append((str(m_row[0]), str(m_row[1]), str(m_row[2])))
    for nc in postproc["concept_groups"]["node_clusters"]:
        node_cluster_rows.append((str(nc["cluster_id"]), str(nc["layer"]), str(nc["canonical_label"]), None, int(nc["member_count"]), int(nc["paper_count"])))
    for m_row in postproc["concept_groups"]["node_cluster_members"]:
        node_cluster_member_rows.append((str(m_row[0]), str(m_row[1]), str(m_row[2])))

    link_bundle_rows = []
    link_bundle_member_rows = []
    for layer_name in ("L1", "L2", "L2_ortholog", "L3"):
        ld = postproc["layers"][layer_name]
        for lb in ld["link_bundles"]:
            link_bundle_rows.append(
                (str(lb["bundle_id"]), str(lb["layer"]), str(lb["source_cluster_id"]), str(lb["target_cluster_id"]), str(lb["predicate_family"]), int(lb["directed"]), int(lb["paper_count"]), int(lb["claim_count"]), int(lb["strict_link_count"]), str(lb["context_agreement"]), int(lb["modality_discordant"]), str(lb["context_diff_json"]))
            )
        for bm_row in ld["link_bundle_members"]:
            link_bundle_member_rows.append((str(bm_row[0]), str(bm_row[1])))

    unresolved_rows = [
        (str(uc["kind"]), str(uc["canonical_label"]), str(uc["sample_label"]), int(uc["paper_count"]), int(uc["occurrence_count"]), str(uc["suggested_action"]))
        for uc in postproc["unresolved_candidates"]
    ]
    two_paper_edge_rows = []
    for tpe in cm_doc.get("two_paper_edges") or ():
        recomp = tpe.get("recomputed_support") or {}
        two_paper_edge_rows.append(
            (
                str(tpe["key"]),
                str(tpe["edge_kind"]),
                str(tpe["source"]),
                str(tpe["target"]),
                str(tpe["source_label"]),
                str(tpe["target_label"]),
                int(bool(tpe["directed"])),
                str(tpe["predicate_family"]),
                str(tpe["predicate_family_label"]),
                json.dumps(tpe["context"], sort_keys=True),
                int(tpe["n_claims"]),
                int(tpe["n_papers"]),
                int(tpe["n_independent_papers"]),
                json.dumps(tpe["paper_ids"]),
                json.dumps(tpe["papers"], sort_keys=True),
                json.dumps(tpe["directions"]),
                int(bool(tpe["directions_agree"])),
                str(tpe["direction_status"]),
                json.dumps(tpe["direction_counts"], sort_keys=True),
                str(tpe["independence_rule"]),
                json.dumps(tpe.get("shared_authors") or ()),
                int(bool(recomp.get("supported", False))),
                str(recomp.get("status", "none")),
                json.dumps(recomp, sort_keys=True),
            )
        )
    counts = cm_doc["counts"]
    meta_row = (
        ms.MAP_SQLITE_SCHEMA_VERSION,
        FIXED_BUILT_AT,
        FIXED_COMMIT,
        len(paper_rows),
        len(claim_rows),
        len(node_rows),
        len(link_rows),
        int(counts["edge"]),
        int(counts["claim"]),
        len(mp_rows),
        len(ot_rows),
        ms.DATA_LICENSE_NOTE,
    )
    with tempfile.TemporaryDirectory(prefix="kan390_legacy_") as td:
        db_p = Path(td) / "legacy.sqlite"
        gz_p = Path(td) / "legacy.sqlite.gz"
        conn = sqlite3.connect(db_p)
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = NORMAL")
            ms._create_schema(conn)
            conn.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", meta_row)
            conn.executemany("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", paper_rows)
            conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", node_rows)
            conn.executemany("INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", link_rows)
            conn.executemany("INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", claim_rows)
            conn.executemany("INSERT INTO claim_diseases VALUES (?,?)", claim_disease_rows)
            conn.executemany("INSERT INTO method_performance_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", mp_rows)
            conn.executemany("INSERT INTO open_targets_derived VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ot_rows)
            conn.executemany("INSERT INTO node_clusters VALUES (?,?,?,?,?,?)", node_cluster_rows)
            conn.executemany("INSERT INTO node_cluster_members VALUES (?,?,?)", node_cluster_member_rows)
            conn.executemany("INSERT INTO link_bundles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", link_bundle_rows)
            conn.executemany("INSERT INTO link_bundle_members VALUES (?,?)", link_bundle_member_rows)
            conn.executemany("INSERT INTO unresolved_term_candidates VALUES (?,?,?,?,?,?)", unresolved_rows)
            conn.executemany(
                "INSERT INTO two_paper_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                two_paper_edge_rows,
            )
            conn.commit()
            conn.execute("VACUUM")
        finally:
            conn.close()
        with db_p.open("rb") as src_in, gz_p.open("wb") as raw_out:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0) as gz_out:
                shutil.copyfileobj(src_in, gz_out, length=1 << 20)
        return (
            hashlib.sha256(db_p.read_bytes()).hexdigest(),
            hashlib.sha256(gz_p.read_bytes()).hexdigest(),
        )


def test_streaming_sqlite_matches_legacy_postprocess_byte_for_byte(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    for pdir in sorted(papers_root.glob("*/*")):
        assert validate_entry(pdir, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)

    legacy_db_sha, legacy_gz_sha = _legacy_build_sqlite_bytes(exp_dir, papers_root, reg)

    # Case 1: claims_map_doc=None (reads claims_map.json from disk)
    rel_disk = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_disk",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
    )
    assert rel_disk["sha256"] == legacy_db_sha
    assert rel_disk["gz_sha256"] == legacy_gz_sha

    # Confirm fixture actually exercises concept_groups, L1/L2/L3, unresolved, MP, and two_paper_edges
    with sqlite3.connect(rel_disk["sqlite_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM node_clusters WHERE layer = 'concept_group'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM link_bundles WHERE layer = 'L1'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM link_bundles WHERE layer = 'L2'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM link_bundles WHERE layer = 'L3'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM unresolved_term_candidates WHERE kind = 'assay'").fetchone()[0] >= 1
        assert conn.execute("SELECT COUNT(*) FROM method_performance_claims").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM two_paper_edges").fetchone()[0] >= 1

    # Case 2: claims_map_doc supplied -> must NOT read claims_map.json from disk
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    cm_path_resolved = (exp_dir / "claims_map.json").resolve()
    orig_read_text = Path.read_text

    def forbid_cm_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.resolve() == cm_path_resolved:
            raise AssertionError("build_map_sqlite_release re-read claims_map.json when claims_map_doc was passed")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", forbid_cm_read)
    rel_mem = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_mem",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
        claims_map_doc=cm_doc,
    )
    assert rel_mem["sha256"] == legacy_db_sha
    assert rel_mem["gz_sha256"] == legacy_gz_sha

    # Case 3: consume_v02_entries=True clears caller's list; default False leaves it intact
    from a4b.site import _load_site_entries

    loaded = _load_site_entries(papers_root, reg)
    v02_keep = list(loaded["v02_entries"])
    orig_len = len(v02_keep)
    rel_keep = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_keep",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        v02_entries=v02_keep,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
        claims_map_doc=cm_doc,
    )
    assert len(v02_keep) == orig_len
    assert rel_keep["sha256"] == legacy_db_sha
    assert rel_keep["gz_sha256"] == legacy_gz_sha

    v02_consume = list(loaded["v02_entries"])
    rel_consume = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_consume",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        v02_entries=v02_consume,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
        claims_map_doc=cm_doc,
        consume_v02_entries=True,
    )
    assert v02_consume == []
    assert rel_consume["sha256"] == legacy_db_sha
    assert rel_consume["gz_sha256"] == legacy_gz_sha


def test_claims_map_doc_still_requires_regular_claims_map_file(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)
    cm_path = exp_dir / "claims_map.json"
    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    cm_path.unlink()
    with pytest.raises(FileNotFoundError, match="claims_map.json"):
        ms.build_map_sqlite_release(
            exp_dir,
            tmp_path / "rel_missing",
            papers_root=papers_root,
            repo_root=REPO_ROOT,
            reg=reg,
            built_at=FIXED_BUILT_AT,
            build_commit=FIXED_COMMIT,
            skip_git_history=True,
            claims_map_doc=cm_doc,
        )


def test_iter_postprocess_layers_order_and_exact_parity(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))

    legacy = postprocess_claims_map(cm_doc, reg=reg, repo_root=REPO_ROOT, papers_root=papers_root)
    streamed = list(iter_postprocess_layers(cm_doc, reg=reg, repo_root=REPO_ROOT, papers_root=papers_root))
    assert [name for name, _ in streamed] == ["unresolved", "L1", "L2", "L3", "L2_ortholog", "concept_groups"]
    by_name = dict(streamed)

    assert by_name["unresolved"] == legacy["unresolved_candidates"]
    for lname in ("L1", "L2", "L2_ortholog"):
        leg_l = legacy["layers"][lname]
        assert by_name[lname]["node_clusters"] == [
            (
                str(nc["cluster_id"]),
                str(nc["layer"]),
                str(nc["canonical_label"]),
                str(nc["registry_id"]) if nc.get("registry_id") is not None else None,
                int(nc["member_count"]),
                int(nc["paper_count"]),
            )
            for nc in leg_l["node_clusters"]
        ]
        assert by_name[lname]["node_cluster_members"] == leg_l["node_cluster_members"]
        assert by_name[lname]["link_bundles"] == [
            (
                str(lb["bundle_id"]),
                str(lb["layer"]),
                str(lb["source_cluster_id"]),
                str(lb["target_cluster_id"]),
                str(lb["predicate_family"]),
                int(lb["directed"]),
                int(lb["paper_count"]),
                int(lb["claim_count"]),
                int(lb["strict_link_count"]),
                str(lb["context_agreement"]),
                int(lb["modality_discordant"]),
                str(lb["context_diff_json"]),
            )
            for lb in leg_l["link_bundles"]
        ]
        assert by_name[lname]["link_bundle_members"] == leg_l["link_bundle_members"]

    assert by_name["L3"]["link_bundles"] == [
        (
            str(lb["bundle_id"]),
            str(lb["layer"]),
            str(lb["source_cluster_id"]),
            str(lb["target_cluster_id"]),
            str(lb["predicate_family"]),
            int(lb["directed"]),
            int(lb["paper_count"]),
            int(lb["claim_count"]),
            int(lb["strict_link_count"]),
            str(lb["context_agreement"]),
            int(lb["modality_discordant"]),
            str(lb["context_diff_json"]),
        )
        for lb in legacy["layers"]["L3"]["link_bundles"]
    ]
    assert by_name["L3"]["link_bundle_members"] == legacy["layers"]["L3"]["link_bundle_members"]
    assert by_name["concept_groups"]["node_clusters"] == [
        (
            str(nc["cluster_id"]),
            str(nc["layer"]),
            str(nc["canonical_label"]),
            None,
            int(nc["member_count"]),
            int(nc["paper_count"]),
        )
        for nc in legacy["concept_groups"]["node_clusters"]
    ]
    assert by_name["concept_groups"]["node_cluster_members"] == legacy["concept_groups"]["node_cluster_members"]


def test_kan291_max_staged_papers_is_60() -> None:
    import test_kan291_incremental_gate_dryrun as t291

    assert t291.MAX_STAGED_PAPERS == 60


def test_b1_l1_noform_sibling_groups_association_with_key_before_node() -> None:
    """Association ends with keys sorting before 'node' (e.g. 'kind') must still group form vs no-form siblings."""
    def _lk_key(ends: list[dict[str, Any]]) -> str:
        return json.dumps(
            ["associated_with", [json.dumps(e, sort_keys=True) for e in ends], {"taxon": HUMAN}, "continuous", []],
            sort_keys=True,
        )

    def _link(k: str, pid: str, direction: str) -> dict[str, Any]:
        return {
            "key": k,
            "source": "gene:A",
            "target": "gene:B",
            "directed": False,
            "predicate_family": "associated_with",
            "predicate_family_label": "Associated with",
            "context": {"taxon": HUMAN},
            "n_claims": 1,
            "n_papers": 1,
            "papers": [
                {
                    "paper_id": pid,
                    "year": 2024,
                    "dataset_ids": [],
                    "claims": [
                        {
                            "claim_id": f"{pid}.c01",
                            "direction": direction,
                            "significance": "significant",
                            "significance_label": "Significant",
                        }
                    ],
                }
            ],
            "directions": [direction],
            "directions_agree": True,
            "independence_rule": "different_paper_ids",
            "status": "claim",
        }

    def _node(nid: str, lbl: str) -> dict[str, Any]:
        return {
            "id": nid,
            "key": nid.split(":", 1)[1],
            "label": lbl,
            "kind": "gene",
            "kind_label": "Gene",
            "has_registry_id": False,
            "n_claims": 2,
            "n_papers": 2,
        }

    # End B carries "kind", so its JSON sorts before end A even though "gene:B" > "gene:A".
    end_a = {"node": "gene:A"}
    end_a_form = {"node": "gene:A", "form": {"modifications": ["phosphorylated"]}}
    end_b = {"kind": "protein", "node": "gene:B"}
    cm = {
        "nodes": [_node("gene:A", "PROBE_A"), _node("gene:B", "PROBE_B")],
        "links": [
            _link(_lk_key([end_a, end_b]), "PMC9990001", "increase"),
            _link(_lk_key([end_a_form, end_b]), "PMC9990002", "decrease"),
        ],
    }

    layers = dict(iter_postprocess_layers(cm, reg=None, repo_root=REPO_ROOT, include_unresolved=False))
    stream_flags = [json.loads(r[11]).get("form_discordant") for r in layers["L1"]["link_bundles"] if r[4] == "associated_with"]
    assert stream_flags == [True, True]

    pp = postprocess_claims_map(cm, reg=None, repo_root=REPO_ROOT)
    legacy_flags = [
        json.loads(b["context_diff_json"]).get("form_discordant")
        for b in pp["layers"]["L1"]["link_bundles"]
        if b["predicate_family"] == "associated_with"
    ]
    assert legacy_flags == [True, True]


def test_insert_batches_and_release_at_batch_size_2(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (x INTEGER PRIMARY KEY)")
    n_inserted = ms._insert_batches(conn, "INSERT INTO t VALUES (?)", ((i,) for i in range(5)), batch_size=2)
    assert n_inserted == 5
    assert [r[0] for r in conn.execute("SELECT x FROM t ORDER BY x")] == [0, 1, 2, 3, 4]
    with pytest.raises(ValueError, match="batch_size must be positive"):
        ms._insert_batches(conn, "INSERT INTO t VALUES (?)", [], batch_size=0)
    conn.close()

    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)

    rel_default = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_default",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
    )
    monkeypatch.setattr(ms, "_SQLITE_BATCH_SIZE", 2)
    rel_b2 = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_b2",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
    )
    assert rel_b2["sha256"] == rel_default["sha256"]
    assert rel_b2["gz_sha256"] == rel_default["gz_sha256"]


def test_build_map_sqlite_release_refuses_unknown_layer(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)

    def bad_gen(*_a: Any, **_kw: Any) -> Any:
        yield "unresolved", []
        yield "bogus_layer", {}

    monkeypatch.setattr(ms, "iter_postprocess_layers", bad_gen)
    with pytest.raises(ValueError, match="unexpected post-processing layer"):
        ms.build_map_sqlite_release(
            exp_dir,
            tmp_path / "rel_bad",
            papers_root=papers_root,
            repo_root=REPO_ROOT,
            reg=reg,
            built_at=FIXED_BUILT_AT,
            build_commit=FIXED_COMMIT,
            skip_git_history=True,
        )


def test_n4_l3_semantics_mp_sorting_claim_diseases_ctx_and_layer_leak_check(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. L3 excludes open-question-only papers, preserves L2 row order, and uses L2 cluster labels.
    from a4b.map_postprocess import _build_l3_endpoint_bundles

    l2_input = {
        "l3_inputs": [
            {
                "source": "gene:A",
                "target": "gene:B",
                "paper_ids": {"P1"},
                "claim_ids": {"P1.c1"},
                "directions": ["increase"],
                "predicate_family": "effect_on",
                "member_link_keys": ["lk1"],
                "modality_discordant": False,
                "form_discordant": False,
                "context_diff_rows": [{"paper_ids": ["P1"], "tag": "first"}],
            },
            {
                "source": "gene:A",
                "target": "gene:B",
                "paper_ids": set(),
                "claim_ids": set(),
                "directions": ["decrease"],
                "predicate_family": "associated_with",
                "member_link_keys": ["lk2"],
                "modality_discordant": False,
                "form_discordant": False,
                "context_diff_rows": [{"paper_ids": ["P_OQ"], "tag": "second"}],
            },
        ]
    }
    l3_res = _build_l3_endpoint_bundles(l2_input, labels_by_id={"gene:A": "L2_ALPHA", "gene:B": "L2_BETA"}, sql_only=True)
    assert len(l3_res["link_bundles"]) == 1
    row = l3_res["link_bundles"][0]
    assert row[6] == 1  # paper_count counts only finding paper P1, not P_OQ
    assert row[7] == 1  # claim_count counts only P1.c1
    l3_diff = json.loads(row[11])
    assert l3_diff["source_label"] == "L2_ALPHA"
    assert l3_diff["target_label"] == "L2_BETA"
    assert [r["tag"] for r in l3_diff["rows"]] == ["first", "second"]

    # 2. Method-performance claims sorted by claim_id and filtered to target_pids; MONDO context disease added to claim_diseases.
    papers_root = tmp_path / "papers"
    _write_rich_fixture(papers_root)
    exp_dir = tmp_path / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views, exp_dir, reg=reg, repo_root=REPO_ROOT, skip_git_history=True)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))

    # Add a link with MONDO disease only in context (not on source/target endpoints).
    ctx_mondo = "MONDO:0009999"
    existing_nids = {n["id"] for n in cm_doc["nodes"]}
    for nid, key, lbl in (
        ("gene:ENSG00000165699", "ENSG00000165699", "TSC1"),
        ("gene:ENSG00000103197", "ENSG00000103197", "TSC2"),
    ):
        if nid not in existing_nids:
            cm_doc["nodes"].append(
                {
                    "id": nid,
                    "key": key,
                    "label": lbl,
                    "kind": "gene",
                    "kind_label": "gene",
                    "has_registry_id": True,
                    "n_claims": 1,
                    "n_papers": 1,
                }
            )
            cm_doc["counts"]["nodes"] += 1
    base_lk = dict(cm_doc["links"][0])
    ctx_lk = {
        **base_lk,
        "key": '["effect_on", ["{\\"node\\": \\"gene:ENSG00000165699\\"}", "{\\"node\\": \\"gene:ENSG00000103197\\"}"], {}, null, []]',
        "source": "gene:ENSG00000165699",
        "target": "gene:ENSG00000103197",
        "context": {"taxon": HUMAN, "disease": [ctx_mondo]},
        "papers": [
            {
                "paper_id": "PMC0003901",
                "year": 2026,
                "dataset_ids": None,
                "claims": [
                    {
                        **base_lk["papers"][0]["claims"][0],
                        "claim_id": "PMC0003901.c_ctx_mondo",
                    }
                ],
            }
        ],
        "n_claims": 1,
        "n_papers": 1,
    }
    cm_doc["links"].append(ctx_lk)
    cm_doc["counts"]["links"] += 1
    cm_doc["counts"]["claims"] += 1
    cm_doc["counts"]["claim"] += 1
    (exp_dir / "claims_map.json").write_text(json.dumps(cm_doc), encoding="utf-8")

    mp_template = {
        "method": {"label": "M", "version": "1.0"},
        "comparator": {"label": "B"},
        "comparison_outcome": "outperforms",
        "task": {"label": "t", "target_entity": {}},
        "significance": "significant",
        "evaluation_split": "held_out_external",
        "context_id": "ctx1",
    }
    v02_entries = [
        {
            "paper_id": "PMC0003901",
            "paper": {"access_status": "open_access_reuse"},
            "method_performance_claims": [
                {"claim_id": "PMC0003901.mp_z", "stored": mp_template},
                {"claim_id": "PMC0003901.mp_a", "stored": mp_template},
            ],
        },
        {
            "paper_id": "PMC_EXCLUDED_999",
            "paper": {"access_status": "open_access_reuse"},
            "method_performance_claims": [
                {"claim_id": "PMC_EXCLUDED_999.mp_0", "stored": mp_template},
            ],
        },
    ]
    rel = ms.build_map_sqlite_release(
        exp_dir,
        tmp_path / "rel_n4",
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        v02_entries=v02_entries,
        built_at=FIXED_BUILT_AT,
        build_commit=FIXED_COMMIT,
        skip_git_history=True,
        claims_map_doc=cm_doc,
    )
    with sqlite3.connect(rel["sqlite_path"]) as conn:
        mp_ids = [r[0] for r in conn.execute("SELECT claim_id FROM method_performance_claims ORDER BY rowid")]
        assert mp_ids == ["PMC0003901.mp_a", "PMC0003901.mp_z"]
        cd = conn.execute(
            "SELECT disease_id FROM claim_diseases WHERE claim_id = ?",
            ("PMC0003901.c_ctx_mondo",),
        ).fetchall()
        assert cd == [(ctx_mondo,)]

    # 3. Leak checker runs on streamed L-layer rows.
    fake_home = "/" + "Users" + "/alice/secret"

    def leak_gen(*_a: Any, **_kw: Any) -> Any:
        yield "unresolved", []
        yield "L1", {
            "node_clusters": [("L1:gene:X", "L1", fake_home, None, 1, 1)],
            "node_cluster_members": [],
            "link_bundles": [],
            "link_bundle_members": [],
        }

    monkeypatch.setattr(ms, "iter_postprocess_layers", leak_gen)
    with pytest.raises(ValueError, match="leaked"):
        ms.build_map_sqlite_release(
            exp_dir,
            tmp_path / "rel_leak",
            papers_root=papers_root,
            repo_root=REPO_ROOT,
            reg=reg,
            built_at=FIXED_BUILT_AT,
            build_commit=FIXED_COMMIT,
            skip_git_history=True,
            claims_map_doc=cm_doc,
        )
