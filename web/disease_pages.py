"""Static disease-viewer page helpers and reviewed open-core disease JSON shards."""

from __future__ import annotations

from html import escape as _html_escape
import json
from pathlib import Path
import re
from typing import Any

MONDO_ID_RE = re.compile(r"^MONDO_[0-9]{7}$")
RELEASE_RE = re.compile(r"^[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?$")
SHARD_KEY_RE = re.compile(r"^disease/views/(?:MONDO_[0-9]{7}|index)\.json$")
INDEX_PATH = "disease/views/index.json"

GENE_ORDER_BASIS = (
    "highest score from a single data source in this view "
    "(the Open Targets overall score, an aggregate, is not used for the order)"
)
EXPRESSION_LABEL = (
    "Expression of associated genes in healthy tissue (baseline levels). "
    "This is not a statement that the disease affects these tissues or cell types."
)


def _assert_no_forbidden_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in {"quote", "evidence_summary"}:
                raise ValueError(f"forbidden field {k!r} in disease shard")
            _assert_no_forbidden_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_forbidden_keys(item)


def _extract_ot_release(d_doc: dict[str, Any], folder_id: str, repo_root: Path | None) -> str:
    releases: set[str] = set()
    for g in d_doc.get("genes") or []:
        for src in g.get("sources") or []:
            if src.get("layer") != "open_core":
                continue
            rel = src.get("release")
            if isinstance(rel, str) and RELEASE_RE.fullmatch(rel):
                releases.add(rel)
    if len(releases) == 1:
        return next(iter(releases))
    if releases:
        return sorted(releases)[-1]

    if repo_root is not None:
        mpath = repo_root / "imports" / "open_targets_open_core" / folder_id / "manifest.json"
        if not mpath.is_symlink() and mpath.is_file():
            try:
                mdoc = json.loads(mpath.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                mdoc = None
            if isinstance(mdoc, dict):
                rel = mdoc.get("release")
                if isinstance(rel, str) and RELEASE_RE.fullmatch(rel):
                    return rel
    return ""


def _build_reviewed_disease_payload(
    d_doc: dict[str, Any],
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    d_info = d_doc["disease"]
    curie = str(d_info["id"])
    folder_id = curie.replace(":", "_", 1) if curie.startswith("MONDO:") else curie
    if not MONDO_ID_RE.fullmatch(folder_id):
        raise ValueError(f"disease shard requires MONDO_0000000 ID, got {curie!r}")

    ot_release = _extract_ot_release(d_doc, folder_id, repo_root)

    genes_out: list[dict[str, Any]] = []
    for g in d_doc.get("genes") or []:
        if not g.get("in_open_sources"):
            continue
        open_srcs = [
            {
                "source": s["source"],
                "source_name": s["source_name"],
                "licence": s["licence"],
                "layer": "open_core",
                "score": s.get("score"),
                **({"release": s["release"]} if s.get("release") else {}),
            }
            for s in (g.get("sources") or [])
            if s.get("layer") == "open_core"
        ]
        if not open_srcs:
            continue
        order = g.get("order") or {}
        genes_out.append(
            {
                "gene_id": g["gene_id"],
                "symbol": g["symbol"],
                "rank": g.get("rank"),
                "order_score": order.get("score"),
                "order_source": order.get("source"),
                "order_source_name": order.get("source_name"),
                "sources": open_srcs,
                "linked_claims": list(g.get("linked_claims") or []),
            }
        )

    drugs_out: list[dict[str, Any]] = []
    for d in d_doc.get("drugs") or []:
        if not d.get("in_open_sources"):
            continue
        open_links = [
            {
                "source": dl["source"],
                "source_name": dl["source_name"],
                "licence": dl["licence"],
                "layer": "open_core",
                "stages": list(dl.get("stages") or []),
                "stage_labels": list(dl.get("stage_labels") or []),
            }
            for dl in (d.get("disease_links") or [])
            if dl.get("layer") == "open_core"
        ]
        if not open_links:
            continue
        drugs_out.append(
            {
                "drug_id": d["drug_id"],
                "name": d["name"],
                "name_as_given": d.get("name_as_given"),
                "in_open_sources": True,
                "disease_links": open_links,
                "targets": [],
            }
        )

    claims_out: list[dict[str, Any]] = []
    for c in d_doc.get("claims") or []:
        if c.get("layer") != "open_core":
            continue
        claims_out.append(
            {
                "claim_id": c["claim_id"],
                "paper_id": c["paper_id"],
                "sentence": c["sentence"],
                "status": c["status"],
                "status_label": c["status_label"],
                "predicate": c["predicate"],
                "predicate_label": c["predicate_label"],
                "direction": c["direction"],
                "direction_label": c["direction_label"],
                "linked": bool(c.get("linked")),
                **({"not_linked_reason": c["not_linked_reason"]} if c.get("not_linked_reason") else {}),
            }
        )

    sources_out = [
        {
            "source": s["source"],
            "source_name": s["source_name"],
            "licence": s["licence"],
            "layer": "open_core",
            "url": s.get("url"),
            "note": s.get("note") or "",
        }
        for s in (d_doc.get("sources") or [])
        if "open_core" in (s.get("layers") or [])
    ]

    stats = d_doc.get("stats") or {}
    payload: dict[str, Any] = {
        "api_version": "1",
        "disease_id": folder_id,
        "disease_curie": curie,
        "disease_name": str(d_info["name"]),
        "ot_release": ot_release,
        "layer": "open_core",
        "view_origin": "reviewed_stored",
        "reviewed": True,
        "cached": False,
        "origin_label": "Reviewed, checksummed stored view",
        "stats": {
            "genes_associated": int(stats.get("genes_associated", len(genes_out))),
            "drugs": int(stats.get("drugs", len(drugs_out))),
            "claims_from_papers": int(stats.get("claims_from_papers", len(claims_out))),
            "map_links": len(claims_out),
            "expression_genes": 0,
        },
        "gene_order_basis": GENE_ORDER_BASIS,
        "expression_label": EXPRESSION_LABEL,
        "genes": genes_out,
        "drugs": drugs_out,
        "claims": claims_out,
        "expression": [],
        "sources": sources_out,
        "map_links": [],
        "truncation": {
            "associated_targets_total": len(genes_out),
            "associated_targets_truncated": False,
        },
    }
    _assert_no_forbidden_keys(payload)
    return payload


def build_disease_view_shards(
    export: dict[str, Any],
    *,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Build static JSON shards for all reviewed stored diseases (`disease/views/<MONDO_ID>.json` and `index.json`)."""
    out: dict[str, str] = {}
    index_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for d_doc in export.get("diseases") or []:
        payload = _build_reviewed_disease_payload(d_doc, repo_root=repo_root)
        did = payload["disease_id"]
        if did in seen_ids:
            raise ValueError(f"duplicate disease_id {did!r} in disease view shards")
        seen_ids.add(did)
        rel = f"disease/views/{did}.json"
        if not SHARD_KEY_RE.fullmatch(rel):
            raise ValueError(f"invalid disease view shard key {rel!r}")
        out[rel] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        index_rows.append(
            {
                "disease_id": did,
                "disease_curie": payload["disease_curie"],
                "disease_name": payload["disease_name"],
                "ot_release": payload["ot_release"],
                "genes_associated": payload["stats"]["genes_associated"],
                "drugs": payload["stats"]["drugs"],
                "claims_from_papers": payload["stats"]["claims_from_papers"],
                "reviewed": True,
                "view_origin": "reviewed_stored",
                "file": f"{did}.json",
            }
        )

    index_doc = {
        "v": 1,
        "diseases": sorted(index_rows, key=lambda r: r["disease_id"]),
    }
    out[INDEX_PATH] = json.dumps(index_doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return out


def render_disease_viewer_hero(site_url: str) -> str:
    """Render the static hero banner for `disease/index.html`."""
    _ = site_url
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <p class="eyebrow"><a href="../desk/index.html">&larr; All diseases</a></p>
      <h1>Disease view</h1>
      <p class="hero-sub">Open-core Open Targets genes, drugs, and baseline expression paired with claims from the map.</p>
    </section>
    """


def render_disease_viewer_body(site_url: str) -> str:
    """Render the DOM mount container, MONDO lookup form, and noscript fallback for `disease/index.html`."""
    clean_site = (site_url or "").strip().rstrip("/")
    if not clean_site.startswith("https://"):
        clean_site = "https://agents4bio.com"
    return (
        '\n    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        '      <form class="disease-lookup-form" data-disease-lookup method="get" action="">\n'
        '        <label class="disease-lookup-label" for="disease-mondo-input">MONDO disease ID</label>\n'
        '        <div class="disease-lookup-row">\n'
        '          <input id="disease-mondo-input" name="id" class="search-field code-id" type="search" '
        'placeholder="MONDO_0001734" pattern="^MONDO_[0-9]{7}$" maxlength="13" autocomplete="off" />\n'
        '          <button type="submit" class="btn-primary">Load disease</button>\n'
        "        </div>\n"
        "      </form>\n"
        f'      <div class="disease-viewer" data-disease-viewer data-views-base="./views/" data-api-base="/api/disease" '
        f'data-desk-href="../desk/index.html" data-map-href="../map/index.html" data-paper-href="../paper/index.html" '
        f'data-site-url="{_html_escape(clean_site, quote=True)}">\n'
        '        <div class="progress-surface" data-disease-viewer-loading>Loading disease view&hellip;</div>\n'
        "        <noscript>\n"
        '          <div class="progress-surface">\n'
        '            JavaScript is required to view individual disease pages. <a href="../desk/index.html">Browse listed diseases &rarr;</a>\n'
        "          </div>\n"
        "        </noscript>\n"
        "      </div>\n"
        "    </section>\n"
    )
