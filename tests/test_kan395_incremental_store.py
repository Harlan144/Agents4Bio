"""Tests for KAN-395 Track C: standalone incremental entity-indexed map store."""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import sqlite3
from typing import Any

import pytest

from a4b.incremental_map_store import IncrementalMapStore, SCHEMA_VERSION
from a4b.map_postprocess import postprocess_claims_map

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_claim(
    claim_id: str,
    source: str,
    target: str,
    predicate_family: str,
    direction: str,
    *,
    source_label: str | None = None,
    target_label: str | None = None,
    source_has_registry_id: bool | None = None,
    target_has_registry_id: bool | None = None,
    claim_type: str = "finding",
    context: dict[str, Any] | None = None,
    source_form: dict[str, Any] | None = None,
    target_form: dict[str, Any] | None = None,
    source_end: dict[str, Any] | None = None,
    target_end: dict[str, Any] | None = None,
    link_key: str | None = None,
    significance: str | None = "significant",
) -> dict[str, Any]:
    cl: dict[str, Any] = {
        "claim_id": claim_id,
        "source": source,
        "target": target,
        "predicate_family": predicate_family,
        "direction": direction,
        "claim_type": claim_type,
        "significance": significance,
    }
    if source_label is not None:
        cl["source_label"] = source_label
    if target_label is not None:
        cl["target_label"] = target_label
    if source_has_registry_id is not None:
        cl["source_has_registry_id"] = source_has_registry_id
    if target_has_registry_id is not None:
        cl["target_has_registry_id"] = target_has_registry_id
    if context is not None:
        cl["context"] = context
    if source_form is not None:
        cl["source_form"] = source_form
    if target_form is not None:
        cl["target_form"] = target_form
    if source_end is not None:
        cl["source_end"] = source_end
    if target_end is not None:
        cl["target_end"] = target_end
    if link_key is not None:
        cl["link_key"] = link_key
    return cl


def _make_paper(paper_id: str, year: int, claims: list[dict[str, Any]], content_sha: str | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "paper_id": paper_id,
        "year": year,
        "claims": claims,
    }
    if content_sha is not None:
        doc["content_sha"] = content_sha
    return doc


def test_incremental_matches_full_rebuild_across_add_edit_delete(tmp_path: Path) -> None:
    p1 = _make_paper(
        "PMC1000001",
        2023,
        [
            _make_claim(
                "PMC1000001.c1",
                "gene:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "increase",
                source_label="TP53",
                target_label="diabetes mellitus",
                context={"taxon": "NCBITaxon:9606"},
            ),
            _make_claim(
                "PMC1000001.c2",
                "gene:ENSG00000141510",
                "gene:ENSG00000012048",
                "effect_on",
                "decrease",
                source_label="TP53",
                target_label="BRCA1",
                context={"taxon": "NCBITaxon:9606"},
            ),
        ],
    )
    p2 = _make_paper(
        "PMC1000002",
        2024,
        [
            # Reversed order for symmetric associated_with + protein modality collapses into gene:ENSG00000141510
            _make_claim(
                "PMC1000002.c1",
                "disease:MONDO:0005015",
                "protein:ENSG00000141510",
                "associated_with",
                "increase",
                source_label="diabetes mellitus",
                target_label="p53",
                context={"taxon": "NCBITaxon:9606"},
            ),
            # Form sibling on same effect_on edge with opposite direction
            _make_claim(
                "PMC1000002.c2",
                "rna:ENSG00000141510",
                "gene:ENSG00000012048",
                "effect_on",
                "increase",
                source_label="TP53 mRNA",
                target_label="BRCA1",
                context={"taxon": "NCBITaxon:9606"},
                source_form={"modifications": [{"type": "phosphorylated", "residue": "S", "position": 15}]},
            ),
        ],
    )
    p3 = _make_paper(
        "PMC1000003",
        2025,
        [
            _make_claim(
                "PMC1000003.c1",
                "gene:ENSG00000139618",
                "gene:ENSG00000157764",
                "effect_on",
                "increase",
                source_label="BRCA2",
                target_label="BRAF",
                context={"taxon": "NCBITaxon:9606"},
            ),
            _make_claim(
                "PMC1000003.c2",
                "gene:ENSG00000141510",
                "gene:ENSG00000141510",
                "associated_with",
                "increase",
                source_label="TP53",
                target_label="TP53",
                context={"taxon": "NCBITaxon:9606"},
            ),
        ],
    )
    # Edited version of p1: flips c1 direction and drops c2; adds an open_question claim.
    p1_edited = _make_paper(
        "PMC1000001",
        2023,
        [
            _make_claim(
                "PMC1000001.c1",
                "gene:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "decrease",
                source_label="TP53",
                target_label="diabetes mellitus",
                context={"taxon": "NCBITaxon:9606"},
            ),
            _make_claim(
                "PMC1000001.c3",
                "gene:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "not_stated",
                source_label="TP53",
                target_label="diabetes mellitus",
                claim_type="open_question",
                context={"taxon": "NCBITaxon:9606"},
            ),
        ],
    )
    p4 = _make_paper(
        "PMC1000004",
        2026,
        [
            _make_claim(
                "PMC1000004.c1",
                "protein:ENSG00000141510",
                "gene:ENSG00000012048",
                "effect_on",
                "increase",
                source_label="p53",
                target_label="BRCA1",
                context={"taxon": "NCBITaxon:9606"},
            ),
        ],
    )

    inc_path = tmp_path / "inc.sqlite"
    fresh_path = tmp_path / "fresh.sqlite"

    with IncrementalMapStore(inc_path, repo_root=REPO_ROOT) as inc:
        r1 = inc.apply_batch([p1, p2])
        assert r1.papers_upserted == 2
        assert r1.papers_deleted == 0
        assert r1.total_papers == 2

        # Re-applying identical p1 is skipped.
        r_noop = inc.apply_batch([p1])
        assert r_noop.papers_skipped_unchanged == 1
        assert r_noop.papers_upserted == 0
        assert r_noop.dirty_bundle_keys == 0

        r2 = inc.apply_batch([p3])
        assert r2.papers_upserted == 1
        assert r2.total_papers == 3

        # Edit p1, add p4, delete p3 in one atomic batch.
        r3 = inc.apply_batch([p1_edited, p4], ["PMC1000003"])
        assert r3.papers_upserted == 2
        assert r3.papers_deleted == 1
        assert r3.total_papers == 3
        inc_snap = inc.snapshot()

        # Verify p3-only nodes/bundles are gone.
        assert inc.get_node("gene:ENSG00000139618") is None
        assert inc.get_node("gene:ENSG00000157764") is None

        # Verify TP53 label fell back cleanly from "TP53" -> "TP53" (p1_edited still has TP53).
        tp53 = inc.get_node("gene:ENSG00000141510")
        assert tp53 is not None
        assert tp53["label"] == "TP53"
        assert tp53["paper_count"] == 3
        assert tp53["claim_count"] == 4
        assert tp53["open_question_count"] == 1

    with IncrementalMapStore(fresh_path, repo_root=REPO_ROOT) as fresh:
        fresh.apply_batch([p1_edited, p2, p4])
        fresh_snap = fresh.snapshot()

    assert inc_snap == fresh_snap

    # Also test label fallback when the gene-modality paper is deleted (protein label "p53" takes over).
    with IncrementalMapStore(inc_path, repo_root=REPO_ROOT) as inc:
        inc.apply_batch([], ["PMC1000001"])
        tp53_after = inc.get_node("gene:ENSG00000141510")
        assert tp53_after is not None
        assert tp53_after["label"] == "p53"
        snap_after = inc.snapshot()
    with IncrementalMapStore(tmp_path / "fresh2.sqlite", repo_root=REPO_ROOT) as fresh2:
        fresh2.apply_batch([p2, p4])
        assert snap_after == fresh2.snapshot()


def test_form_discordant_with_end_keys_sorting_before_node(tmp_path: Path) -> None:
    """Verify JSON-sorted stripped ends match `map_postprocess` when a key sorts before `'node'`."""
    gene = "gene:ENSG00000141510"
    end_with_form = {"form": {"isoform": "v1"}, "node": gene}
    end_with_measurement = {"measurement": "x", "node": gene}
    end_plain = {"node": gene}

    # Build canonical strict link_keys matching map_postprocess format:
    # Claim A has `form` (sorts before `measurement`) and `measurement`.
    # Claim B has plain `node` (sorts AFTER `measurement`) and `measurement`.
    # After stripping `form`, Claim A becomes `[measurement, node]` — matching Claim B ONLY if re-sorted!
    key_a = json.dumps(
        [
            "associated_with",
            [json.dumps(end_with_form, sort_keys=True), json.dumps(end_with_measurement, sort_keys=True)],
            json.dumps({"taxon": "NCBITaxon:9606"}, sort_keys=True),
            None,
            [],
        ],
        sort_keys=True,
    )
    key_b = json.dumps(
        [
            "associated_with",
            [json.dumps(end_with_measurement, sort_keys=True), json.dumps(end_plain, sort_keys=True)],
            json.dumps({"taxon": "NCBITaxon:9606"}, sort_keys=True),
            None,
            [],
        ],
        sort_keys=True,
    )

    p1 = _make_paper(
        "PMC2000001",
        2024,
        [
            _make_claim(
                "PMC2000001.c1",
                gene,
                gene,
                "associated_with",
                "increase",
                source_label="TP53",
                target_label="TP53",
                link_key=key_a,
            )
        ],
    )
    p2 = _make_paper(
        "PMC2000002",
        2024,
        [
            _make_claim(
                "PMC2000002.c1",
                gene,
                gene,
                "associated_with",
                "decrease",
                source_label="TP53",
                target_label="TP53",
                link_key=key_b,
            )
        ],
    )

    # Cross-check against map_postprocess.postprocess_claims_map directly.
    cm = {
        "nodes": [
            {"id": gene, "label": "TP53", "kind": "gene", "kind_label": "gene", "key": "ENSG00000141510", "has_registry_id": True, "n_claims": 2, "n_papers": 2}
        ],
        "links": [
            {
                "key": key_a,
                "source": gene,
                "target": gene,
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "Associated with",
                "context": {"taxon": "NCBITaxon:9606"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC2000001", "year": 2024, "dataset_ids": [], "claims": [{"claim_id": "PMC2000001.c1", "direction": "increase"}]}],
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
            {
                "key": key_b,
                "source": gene,
                "target": gene,
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "Associated with",
                "context": {"taxon": "NCBITaxon:9606"},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [{"paper_id": "PMC2000002", "year": 2024, "dataset_ids": [], "claims": [{"claim_id": "PMC2000002.c1", "direction": "decrease"}]}],
                "directions": ["decrease"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
        ],
    }
    pp = postprocess_claims_map(cm, repo_root=REPO_ROOT)
    l1_pp = {b["key"]: b for b in pp["layers"]["L1"]["links"]}
    assert len(l1_pp) == 2
    assert all(b["form_discordant"] is True for b in l1_pp.values())

    with IncrementalMapStore(tmp_path / "form.sqlite", repo_root=REPO_ROOT) as store:
        store.apply_batch([p1])
        edges1 = store.get_edges_for_node(gene)
        assert len(edges1) == 1
        assert edges1[0]["form_discordant"] == 0

        # Adding sibling p2 flips BOTH bundles to form_discordant=1.
        store.apply_batch([p2])
        edges2 = {e["bundle_id"]: e for e in store.get_edges_for_node(gene)}
        assert set(edges2) == set(l1_pp)
        assert all(e["form_discordant"] == 1 for e in edges2.values())
        assert {e["noform_key"] for e in edges2.values()} == {b["noform_key"] for b in l1_pp.values()}

        # Deleting sibling p2 clears form_discordant back to 0 on surviving bundle p1.
        store.apply_batch([], ["PMC2000002"])
        edges3 = store.get_edges_for_node(gene)
        assert len(edges3) == 1
        assert edges3[0]["form_discordant"] == 0
        assert edges3[0]["noform_key"] == next(iter(l1_pp.values()))["noform_key"]


def test_duplicate_claims_same_paper_and_delete_cleanup(tmp_path: Path) -> None:
    p1 = _make_paper(
        "PMC3000001",
        2025,
        [
            _make_claim(
                "PMC3000001.c1",
                "gene:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "increase",
                source_label="TP53",
                target_label="diabetes mellitus",
            ),
            _make_claim(
                "PMC3000001.c2",
                "protein:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "increase",
                source_label="p53",
                target_label="diabetes mellitus",
            ),
        ],
    )
    with IncrementalMapStore(tmp_path / "dup.sqlite", repo_root=REPO_ROOT) as store:
        res = store.apply_batch([p1])
        assert res.total_edges == 1
        assert res.total_claims == 2
        edges = store.get_edges_for_node("gene:ENSG00000141510")
        assert len(edges) == 1
        assert edges[0]["paper_count"] == 1
        assert edges[0]["claim_count"] == 2
        assert edges[0]["cross_modality_consistent"] == 1
        assert edges[0]["modality_discordant"] == 0

        # Canonical node label prefers gene ("TP53") over protein ("p53").
        node = store.get_node("gene:ENSG00000141510")
        assert node is not None
        assert node["label"] == "TP53"
        assert node["paper_count"] == 1
        assert node["claim_count"] == 2
        assert node["degree"] == 1

        # Deleting the only paper leaves all tables cleanly empty.
        res_del = store.apply_batch([], ["PMC3000001"])
        assert res_del.papers_deleted == 1
        assert res_del.bundles_removed == 1
        assert res_del.total_papers == 0
        assert res_del.total_claims == 0
        assert res_del.total_nodes == 0
        assert res_del.total_edges == 0
        assert store.get_node("gene:ENSG00000141510") is None
        assert store.get_node("disease:MONDO:0005015") is None
        assert store.stats()["bundle_count"] == 0


def test_security_and_schema_validation(tmp_path: Path) -> None:
    real_db = tmp_path / "real.sqlite"
    with IncrementalMapStore(real_db, repo_root=REPO_ROOT) as store:
        # Claims table must strictly omit quote and evidence_summary columns.
        conn = sqlite3.connect(real_db)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(claims)").fetchall()}
        conn.close()
        assert "quote" not in cols
        assert "evidence_summary" not in cols
        assert store.meta()["schema_version"] == SCHEMA_VERSION

    # Symlink DB path refused.
    sym_db = tmp_path / "link.sqlite"
    os.symlink(real_db, sym_db)
    with pytest.raises(ValueError, match="symlink"):
        IncrementalMapStore(sym_db, repo_root=REPO_ROOT)

    # Symlink WAL sidecar refused.
    wal_target = tmp_path / "target.wal"
    wal_target.write_bytes(b"")
    other_db = tmp_path / "other.sqlite"
    other_db.write_bytes(b"")
    os.symlink(wal_target, Path(f"{other_db}-wal"))
    with pytest.raises(ValueError, match="symlink sidecar"):
        IncrementalMapStore(other_db, repo_root=REPO_ROOT)

    # Schema version mismatch refused.
    bad_db = tmp_path / "bad_version.sqlite"
    with IncrementalMapStore(bad_db, repo_root=REPO_ROOT):
        pass
    conn = sqlite3.connect(bad_db)
    conn.execute("UPDATE meta SET schema_version = '0.9'")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="schema version mismatch"):
        IncrementalMapStore(bad_db, repo_root=REPO_ROOT)

    # Forbidden quote / evidence_summary fields in input claims refused.
    with IncrementalMapStore(real_db, repo_root=REPO_ROOT) as store:
        bad_paper = _make_paper(
            "PMC4000001",
            2025,
            [
                {
                    **_make_claim(
                        "PMC4000001.c1",
                        "gene:ENSG00000141510",
                        "disease:MONDO:0005015",
                        "associated_with",
                        "increase",
                    ),
                    "quote": "verbatim sentence must be rejected",
                }
            ],
        )
        with pytest.raises(ValueError, match="forbidden non-empty field 'quote'"):
            store.apply_batch([bad_paper])
        assert store.stats()["paper_count"] == 0

        bad_paper2 = _make_paper(
            "PMC4000002",
            2025,
            [
                {
                    **_make_claim(
                        "PMC4000002.c1",
                        "gene:ENSG00000141510",
                        "disease:MONDO:0005015",
                        "associated_with",
                        "increase",
                    ),
                    "evidence_summary": "should also be rejected",
                }
            ],
        )
        with pytest.raises(ValueError, match="forbidden non-empty field 'evidence_summary'"):
            store.apply_batch([bad_paper2])
        assert store.stats()["paper_count"] == 0

        # Contradictory upsert + delete rejected atomically.
        with pytest.raises(ValueError, match="both papers_to_upsert and paper_ids_to_delete"):
            store.apply_batch([_make_paper("PMC4000003", 2025, [])], ["PMC4000003"])


def test_claim_id_collision_across_papers_rolls_back(tmp_path: Path) -> None:
    p1 = _make_paper(
        "PMC5000001",
        2024,
        [
            _make_claim(
                "SHARED.c1",
                "gene:ENSG00000141510",
                "disease:MONDO:0005015",
                "associated_with",
                "increase",
            )
        ],
    )
    p2_good = _make_paper(
        "PMC5000002",
        2024,
        [
            _make_claim(
                "PMC5000002.c1",
                "gene:ENSG00000012048",
                "disease:MONDO:0005015",
                "associated_with",
                "decrease",
            )
        ],
    )
    p3_bad = _make_paper(
        "PMC5000003",
        2024,
        [
            _make_claim(
                "SHARED.c1",
                "gene:ENSG00000139618",
                "disease:MONDO:0005015",
                "associated_with",
                "increase",
            )
        ],
    )
    with IncrementalMapStore(tmp_path / "rollback.sqlite", repo_root=REPO_ROOT) as store:
        store.apply_batch([p1])
        before = store.snapshot()
        with pytest.raises(ValueError, match="already belongs to paper"):
            store.apply_batch([p2_good, p3_bad])
        assert store.snapshot() == before


def test_small_multi_scale_incremental_latency(tmp_path: Path) -> None:
    rng = random.Random(42)
    genes = [f"gene:ENSG{i:011d}" for i in range(1, 201)]
    diseases = [f"disease:MONDO:{i:07d}" for i in range(1, 41)]
    dirs = ("increase", "decrease", "null")

    def _gen_paper(idx: int) -> dict[str, Any]:
        pid = f"PMC{9000000 + idx}"
        claims = []
        for c in range(4):
            g = rng.choice(genes)
            d = rng.choice(diseases)
            claims.append(
                _make_claim(
                    f"{pid}.c{c}",
                    g,
                    d,
                    "associated_with",
                    rng.choice(dirs),
                    source_label=g.split(":", 1)[1],
                    target_label=d.split(":", 1)[1],
                    context={"taxon": "NCBITaxon:9606"},
                )
            )
        return _make_paper(pid, 2025, claims)

    with IncrementalMapStore(tmp_path / "scale.sqlite", repo_root=REPO_ROOT) as store:
        store.apply_batch([_gen_paper(i) for i in range(200)])
        r_small = store.apply_batch([_gen_paper(200 + i) for i in range(5)])
        store.apply_batch([_gen_paper(205 + i) for i in range(800)])
        r_mid = store.apply_batch([_gen_paper(1005 + i) for i in range(5)])

        assert r_small.total_papers == 205
        assert r_mid.total_papers == 1010
        assert r_mid.dirty_bundle_keys <= 20
        assert r_mid.elapsed_ms < 2000.0
        assert r_small.elapsed_ms < 2000.0
