"""Scale benchmark for Agents for Biology: N synthetic format-0.2 papers.

Generates N valid format-0.2 paper entries in a temporary directory and measures
wall-clock time, peak RSS, and output sizes across:
  1. ``a4b check-paper`` (cold-start CLI sample + warm persistent-process full pass)
  2. ``a4b export-site-data`` (claims_map.json, points.json, contributors.json, index.json)
  3. ``web/build.py`` (_site_dist, map/index.html under the KAN-213 200-link cap, papers/index.html)
  4. Local bare git repo clones (full clone vs ``--filter=blob:none`` vs ``--filter=blob:none --sparse``)
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
from pathlib import Path
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OT_DIR = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DEFAULT_DISEASE = "MONDO:0001734"

PINNED_IDS = {
    "MONDO:0001734",
    "MONDO:0004975",
    "ENSG00000103197",
    "ENSG00000165699",
    "ENSG00000088832",
    "ENSG00000111537",
    "ENSG00000134086",
    "UBERON:0001954",
    "EFO:0005396",
    "OBI:0000070",
}

PINNED_GENE_IDS = [
    "ENSG00000103197",
    "ENSG00000165699",
    "ENSG00000088832",
    "ENSG00000111537",
    "ENSG00000134086",
]

JOURNALS = [
    "Synthetic Biology Letters",
    "Journal of Empirical Genomics",
    "Molecular Assay Reports",
    "Open Cellular Studies",
    "Quantitative Genetics Notes",
    "Computational Pathology Review",
    "Translational Transcriptomics",
    "Functional Proteomics Quarterly",
    "Biomedical Cohort Archive",
    "Systems Pharmacology Communications",
]

AGENTS = ["bench-agent-alpha", "bench-agent-beta", "bench-agent-gamma"]
MODELS = ["bench-model-1", "bench-model-2", "bench-model-3"]


def _rss_bytes(ru_maxrss: int) -> int:
    # Linux reports ru_maxrss in KiB; macOS reports bytes.
    return ru_maxrss if sys.platform == "darwin" else ru_maxrss * 1024


def _dir_stats(path: Path) -> tuple[int, int]:
    """Return (total_bytes, file_count) for regular files and symlinks under path."""
    total = 0
    files = 0
    for root, _, filenames in os.walk(path):
        root_p = Path(root)
        for name in filenames:
            fp = root_p / name
            try:
                total += fp.lstat().st_size
                files += 1
            except OSError:
                pass
    return total, files


def _exec_measured(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run cmd in a child process, avoiding pipe deadlocks, and return wall_s + peak_rss_bytes."""
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd or REPO_ROOT),
            env=env,
            stdout=out_f,
            stderr=err_f,
        )
        _, status, rusage = os.wait4(proc.pid, 0)
        wall_s = time.perf_counter() - t0
        rc = os.waitstatus_to_exitcode(status)
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
    if rc != 0:
        raise RuntimeError(
            f"command failed (exit {rc}): {' '.join(cmd)}\n"
            f"stdout: {stdout[-1500:]}\nstderr: {stderr[-1500:]}"
        )
    return {
        "wall_s": wall_s,
        "peak_rss_bytes": _rss_bytes(rusage.ru_maxrss),
        "stdout": stdout,
        "stderr": stderr,
    }


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    src_path = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing}" if existing else src_path
    return env


def _load_term_pool(repo_root: Path) -> dict[str, Any]:
    seed_doc = yaml.safe_load((repo_root / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    registry_version = str(seed_doc["registry_version"])

    pinned: dict[str, tuple[str, str]] = {}
    genes: list[tuple[str, str]] = []
    diseases: list[tuple[str, str]] = []
    anatomies: list[tuple[str, str]] = []
    assays: list[tuple[str, str]] = []

    terms_path = repo_root / "registry" / "registry_v1_terms.jsonl.gz"
    with gzip.open(terms_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            tid = rec["id"]
            name = rec["name"]
            t = rec.get("type")
            if tid in PINNED_IDS:
                pinned[tid] = (tid, name)
            if t == "gene" and rec.get("taxon") == "NCBITaxon:9606" and tid.startswith("ENSG"):
                if len(genes) < 250:
                    genes.append((tid, name))
            elif t == "disease" and tid.startswith("MONDO:"):
                if len(diseases) < 60:
                    diseases.append((tid, name))
            elif t == "anatomy" and tid.startswith("UBERON:"):
                if len(anatomies) < 20:
                    anatomies.append((tid, name))
            elif t == "assay" and tid.startswith(("EFO:", "OBI:")):
                if len(assays) < 10:
                    assays.append((tid, name))
            if (
                len(pinned) == len(PINNED_IDS)
                and len(genes) >= 250
                and len(diseases) >= 60
                and len(anatomies) >= 20
                and len(assays) >= 10
            ):
                break

    missing = PINNED_IDS - set(pinned)
    if missing:
        raise RuntimeError(f"missing pinned registry IDs: {sorted(missing)}")

    # Ensure pinned Open Targets genes and shared diseases sit at the front of the pools.
    pinned_genes = [pinned[g] for g in PINNED_GENE_IDS]
    seen_g = set(PINNED_GENE_IDS)
    gene_pool = pinned_genes + [g for g in genes if g[0] not in seen_g]

    pinned_diseases = [pinned["MONDO:0001734"], pinned["MONDO:0004975"]]
    seen_d = {"MONDO:0001734", "MONDO:0004975"}
    disease_pool = pinned_diseases + [d for d in diseases if d[0] not in seen_d]

    anatomy_pool = [pinned["UBERON:0001954"]] + [a for a in anatomies if a[0] != "UBERON:0001954"]
    assay_pool = [pinned["EFO:0005396"], pinned["OBI:0000070"]] + [
        a for a in assays if a[0] not in ("EFO:0005396", "OBI:0000070")
    ]

    return {
        "registry_version": registry_version,
        "genes": gene_pool,
        "diseases": disease_pool,
        "anatomies": anatomy_pool,
        "assays": assay_pool,
    }


def generate_synthetic_papers(
    papers_root: Path,
    texts_dir: Path,
    n_papers: int,
    pool: dict[str, Any],
    *,
    seed: int = 209,
) -> dict[str, Any]:
    """Write N valid format-0.2 synthetic paper entries and sibling --text files."""
    if n_papers < 1:
        raise ValueError(f"--n-papers must be >= 1, got {n_papers}")
    rng = random.Random(seed)
    papers_root.mkdir(parents=True, exist_ok=True)
    texts_dir.mkdir(parents=True, exist_ok=True)

    genes: list[tuple[str, str]] = pool["genes"]
    diseases: list[tuple[str, str]] = pool["diseases"]
    anatomies: list[tuple[str, str]] = pool["anatomies"]
    assays: list[tuple[str, str]] = pool["assays"]
    reg_ver: str = pool["registry_version"]

    shared_genes = genes[:20]
    shared_diseases = diseases[:5]
    shared_anatomy = anatomies[0]
    shared_assay = assays[0][0]
    contributors = [f"bench_contrib_{i:02d}" for i in range(1, 26)]

    paper_dirs: list[Path] = []
    text_files: list[Path] = []
    total_claims = 0

    for idx in range(1, n_papers + 1):
        paper_id = f"PMC{9000000 + idx:07d}"
        shard = paper_id[:7]
        entry_dir = papers_root / shard / paper_id
        entry_dir.mkdir(parents=True, exist_ok=True)

        n_claims = 10 + ((idx - 1) % 6)
        total_claims += n_claims

        paper_doc = {
            "schema_version": "0.4",
            "registry_version": reg_ver,
            "paper_id": paper_id,
            "kind": "research",
            "pmid": str(39000000 + idx),
            "pmcid": paper_id,
            "doi": f"10.5555/a4b.bench.{idx:06d}",
            "title": f"Synthetic empirical benchmark study {idx:04d} of gene-disease associations",
            "year": 2016 + ((idx - 1) % 11),
            "journal": JOURNALS[(idx - 1) % len(JOURNALS)],
            "access_status": "open_access_reuse",
            "license": "CC BY 4.0",
            "retracted": False,
            "provenance": {
                "contributor": contributors[(idx - 1) % len(contributors)],
                "agent": AGENTS[(idx - 1) % len(AGENTS)],
                "model": MODELS[(idx - 1) % len(MODELS)],
            },
        }

        anat_var = anatomies[idx % len(anatomies)]
        assay_var = assays[idx % len(assays)][0]
        exp1_id = f"{paper_id}.e01"
        exp2_id = f"{paper_id}.e02"

        experiments_doc = {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "models": [],
            "contexts": [
                {
                    "context_id": "ctx_shared",
                    "taxon": "NCBITaxon:9606",
                    "anatomy": [{"kind": "anatomy", "id": shared_anatomy[0], "label": shared_anatomy[1]}],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "mixed",
                    "age_or_stage": "adult cohort",
                    "disease_state": None,
                },
                {
                    "context_id": "ctx_varied",
                    "taxon": "NCBITaxon:9606",
                    "anatomy": [{"kind": "anatomy", "id": anat_var[0], "label": anat_var[1]}],
                    "cell_type": [],
                    "model_system": "human_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "not_reported",
                    "disease_state": None,
                },
            ],
            "experiments": [
                {
                    "experiment_id": exp1_id,
                    "locator": "Methods; Table 1",
                    "assay": shared_assay,
                    "design": "cross_sectional",
                    "context_id": "ctx_shared",
                    "reported_n": 40 + (idx % 80),
                    "reported_unit": "donor",
                    "data_availability": {"kind": "deposited_accession", "accession_or_file": f"GSE{900000 + idx}"},
                    "datasets": [
                        {
                            "dataset_id": f"GSE{900000 + idx}",
                            "repository": "NCBI GEO",
                            "use": "deposited",
                            "described_as": f"Cohort expression and variant table for synthetic paper {paper_id}.",
                            "source_kind": "repository",
                            "locatable": True,
                        }
                    ],
                },
                {
                    "experiment_id": exp2_id,
                    "locator": "Results; Table 1",
                    "assay": assay_var,
                    "design": "in_silico_reanalysis",
                    "context_id": "ctx_varied",
                    "reported_n": "not_reported",
                    "reported_unit": "not_reported",
                    "data_availability": {"kind": "not_deposited", "accession_or_file": None},
                    "datasets": [],
                },
            ],
        }

        claims: list[dict[str, Any]] = []
        quotes: list[str] = []
        for c_idx in range(1, n_claims + 1):
            is_shared = c_idx <= 4
            if is_shared:
                gene_id, gene_label = shared_genes[(idx + c_idx) % len(shared_genes)]
                dis_id, dis_label = shared_diseases[(idx + c_idx) % len(shared_diseases)]
                ctx_id = "ctx_shared"
                exp_id = exp1_id
                predicate = "differs_between"
                direction = "decrease" if (c_idx == 4 and idx % 10 == 0) else "increase"
            else:
                gene_id, gene_label = rng.choice(genes)
                dis_id, dis_label = rng.choice(diseases)
                ctx_id = "ctx_varied"
                exp_id = exp2_id
                if c_idx % 3 == 0:
                    predicate = "associated_with"
                    direction = "not_stated"
                else:
                    predicate = "differs_between"
                    direction = "decrease" if c_idx % 5 == 0 else "increase"

            pval = float(f"{1.0 + (c_idx % 9) * 0.5:.1f}e-0{4 + (c_idx % 5)}")
            quote = (
                f"In synthetic study {paper_id}, {gene_label} showed a significant {direction} "
                f"in {dis_label} cases compared with unaffected controls (p = {pval:.1e})."
            )
            quotes.append(quote)
            rests_on = "both" if c_idx % 2 == 1 else "text"
            locator: dict[str, Any] = {"section": "Results", "quote": quote}
            if rests_on == "both":
                locator["figure_or_table"] = "Table 1"

            claims.append(
                {
                    "claim_id": f"{paper_id}.c{c_idx:02d}",
                    "subject": {"kind": "gene", "id": gene_id, "label": gene_label},
                    "predicate": predicate,
                    "object": {"kind": "disease", "id": dis_id, "label": dis_label},
                    "direction": direction,
                    "context_id": ctx_id,
                    "comparison": {"type": "two_group", "comparator": {"label": "unaffected controls"}},
                    "significance": "significant",
                    "claim_type": "quantitative_result",
                    "asserted_strength": "associational",
                    "author_certainty": "demonstrated",
                    "backed_by": [exp_id],
                    "reported_stats": {"p_value": pval},
                    "rests_on": rests_on,
                    "locator": locator,
                }
            )

        claims_doc = {
            "schema_version": "0.4",
            "paper_id": paper_id,
            "claims": claims,
            "citations": [],
        }

        (entry_dir / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
        (entry_dir / "experiments.yaml").write_text(
            yaml.safe_dump(experiments_doc, sort_keys=False), encoding="utf-8"
        )
        (entry_dir / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

        text_path = texts_dir / f"{paper_id}.txt"
        text_body = (
            f"[Title]\n{paper_doc['title']}\n\n"
            f"[Methods]\nCohort samples were evaluated.\n\n"
            f"[Results]\n[Table 1]\n" + "\n".join(quotes) + "\n"
        )
        text_path.write_text(text_body, encoding="utf-8")
        paper_dirs.append(entry_dir)
        text_files.append(text_path)

    disk_bytes, disk_files = _dir_stats(papers_root)
    return {
        "n_papers": n_papers,
        "total_claims": total_claims,
        "mean_claims_per_paper": round(total_claims / n_papers, 2),
        "papers_dir_bytes": disk_bytes,
        "papers_dir_files": disk_files,
        "paper_dirs": paper_dirs,
        "text_files": text_files,
    }


def _benchmark_check_paper(
    paper_dirs: list[Path],
    text_files: list[Path],
    n_papers: int,
    check_sample: int,
    env: dict[str, str],
) -> dict[str, Any]:
    sample_n = min(check_sample, n_papers)
    step = max(1, n_papers // sample_n)
    indices = [min(i * step, n_papers - 1) for i in range(sample_n)]

    cli_times: list[float] = []
    cli_peak_rss = 0
    for idx in indices:
        res = _exec_measured(
            [
                sys.executable,
                "-m",
                "a4b.cli",
                "check-paper",
                "--text",
                str(text_files[idx]),
                "--json",
                str(paper_dirs[idx]),
            ],
            env=env,
        )
        payload = json.loads(res["stdout"])
        if payload.get("result") != "passed" or payload.get("errors"):
            raise RuntimeError(f"check-paper failed on {paper_dirs[idx]}: {payload}")
        cli_times.append(res["wall_s"])
        cli_peak_rss = max(cli_peak_rss, res["peak_rss_bytes"])

    mean_cli_s = statistics.mean(cli_times)

    # Warm persistent-process pass over all N entries (single Registry load).
    manifest = [{"entry_dir": str(d), "text_file": str(t)} for d, t in zip(paper_dirs, text_files)]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as mf:
        json.dump(manifest, mf)
        manifest_path = Path(mf.name)
    warm_code = "\n".join(
        [
            "import json, sys, time",
            "from pathlib import Path",
            "from a4b.paper_check_v02 import check_entry",
            "items = json.loads(Path(sys.argv[1]).read_text())",
            "t0 = time.perf_counter()",
            "first = check_entry(Path(items[0]['entry_dir']), Path(items[0]['text_file']), fetch=False)",
            "t1 = time.perf_counter()",
            "fails = []",
            "if first['result'] != 'passed' or first['errors']:",
            "    fails.append((items[0]['entry_dir'], first))",
            "for x in items[1:]:",
            "    r = check_entry(Path(x['entry_dir']), Path(x['text_file']), fetch=False)",
            "    if r['result'] != 'passed' or r['errors']:",
            "        fails.append((x['entry_dir'], r))",
            "t2 = time.perf_counter()",
            "assert not fails, f'failed {len(fails)}: {fails[:3]}'",
            "print(json.dumps({'checked': len(items), 'first_with_registry_load_s': t1 - t0, 'rest_loop_s': t2 - t1}))",
        ]
    )
    try:
        warm_res = _exec_measured([sys.executable, "-c", warm_code, str(manifest_path)], env=env)
    finally:
        manifest_path.unlink(missing_ok=True)
    warm_payload = json.loads(warm_res["stdout"].strip().splitlines()[-1])
    rest_n = max(1, n_papers - 1)
    warm_loop_ms_per_paper = (
        (warm_payload["rest_loop_s"] * 1000.0) / rest_n
        if n_papers > 1
        else warm_payload["first_with_registry_load_s"] * 1000.0
    )

    return {
        "cli_sample": {
            "n_checked": sample_n,
            "total_wall_s": round(sum(cli_times), 4),
            "mean_s_per_paper": round(mean_cli_s, 4),
            "median_s_per_paper": round(statistics.median(cli_times), 4),
            "min_s_per_paper": round(min(cli_times), 4),
            "max_s_per_paper": round(max(cli_times), 4),
            "extrapolated_full_corpus_s": round(mean_cli_s * n_papers, 2),
            "peak_rss_bytes": cli_peak_rss,
        },
        "warm_full_corpus": {
            "n_checked": n_papers,
            "total_wall_s": round(warm_res["wall_s"], 4),
            "first_entry_plus_registry_s": round(warm_payload["first_with_registry_load_s"], 4),
            "remaining_entries_loop_s": round(warm_payload["rest_loop_s"], 4),
            "ms_per_paper_warm": round(warm_loop_ms_per_paper, 3),
            "peak_rss_bytes": warm_res["peak_rss_bytes"],
        },
    }


def _benchmark_export_site_data(
    papers_root: Path,
    ot_dir: Path,
    work_dir: Path,
    env: dict[str, str],
) -> tuple[dict[str, Any], Path]:
    tables_dir = work_dir / "tables"
    views_dir = work_dir / "views"
    export_dir = work_dir / "export"

    t_tables = _exec_measured(
        [sys.executable, "-m", "a4b.cli", "ot-build-tables", str(ot_dir), "--out-dir", str(tables_dir)],
        env=env,
    )
    t_views = _exec_measured(
        [
            sys.executable,
            "-m",
            "a4b.cli",
            "compile-edges",
            "--tables-dir",
            str(tables_dir),
            "--out-dir",
            str(views_dir),
        ],
        env=env,
    )
    t_export = _exec_measured(
        [
            sys.executable,
            "-m",
            "a4b.cli",
            "export-site-data",
            DEFAULT_DISEASE,
            "--papers-root",
            str(papers_root),
            "--views-dir",
            str(views_dir),
            "--out-dir",
            str(export_dir),
        ],
        env=env,
    )

    index_doc = json.loads((export_dir / "index.json").read_text(encoding="utf-8"))
    excluded = index_doc.get("excluded_entries", [])
    if excluded:
        raise RuntimeError(f"export-site-data excluded {len(excluded)} synthetic entries: {excluded[:3]}")
    claims_map_doc = json.loads((export_dir / "claims_map.json").read_text(encoding="utf-8"))
    contributors_doc = json.loads((export_dir / "contributors.json").read_text(encoding="utf-8"))

    file_sizes: dict[str, int] = {}
    for fname in (
        "claims_map.json",
        "points.json",
        "contributors.json",
        "index.json",
        "MONDO_0001734.json",
        "exclusions.csv",
    ):
        fp = export_dir / fname
        file_sizes[fname] = fp.stat().st_size if fp.is_file() else 0

    total_bytes, total_files = _dir_stats(export_dir)
    return (
        {
            "ot_setup": {
                "ot_dir": str(ot_dir.relative_to(REPO_ROOT)) if ot_dir.is_relative_to(REPO_ROOT) else ot_dir.name,
                "ot_build_tables_wall_s": round(t_tables["wall_s"], 4),
                "ot_build_tables_peak_rss_bytes": t_tables["peak_rss_bytes"],
                "compile_edges_wall_s": round(t_views["wall_s"], 4),
                "compile_edges_peak_rss_bytes": t_views["peak_rss_bytes"],
            },
            "wall_s": round(t_export["wall_s"], 4),
            "peak_rss_bytes": t_export["peak_rss_bytes"],
            "total_dir_bytes": total_bytes,
            "total_dir_files": total_files,
            "file_sizes_bytes": file_sizes,
            "counts": {
                **claims_map_doc["counts"],
                "contributors": len(contributors_doc.get("contributors", [])),
                "excluded_entries": len(excluded),
            },
        },
        export_dir,
    )


def _benchmark_web_build(export_dir: Path, dist_dir: Path) -> dict[str, Any]:
    res = _exec_measured(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "web" / "build.py"),
            "--export-dir",
            str(export_dir),
            "--site-url",
            "https://agents4bio.com",
            "--github-repo",
            "example-org/Agents4Bio",
            "--out-dir",
            str(dist_dir),
        ]
    )

    total_bytes, total_files = _dir_stats(dist_dir)
    map_html_path = dist_dir / "map" / "index.html"
    papers_html_path = dist_dir / "papers" / "index.html"
    map_html = map_html_path.read_text(encoding="utf-8")
    papers_html = papers_html_path.read_text(encoding="utf-8")

    link_rows_rendered = len(re.findall(r'class="claim-link-row\b', map_html))
    if link_rows_rendered > 200:
        raise RuntimeError(f"KAN-213 cap exceeded: map/index.html rendered {link_rows_rendered} rows (> 200)")

    tbody_match = re.search(r'<table id="papers-list-table"[^>]*>.*?<tbody>(.*?)</tbody>', papers_html, re.S)
    papers_rows_rendered = len(re.findall(r"<tr\b", tbody_match.group(1))) if tbody_match else 0

    return {
        "wall_s": round(res["wall_s"], 4),
        "peak_rss_bytes": res["peak_rss_bytes"],
        "total_dist_bytes": total_bytes,
        "total_dist_files": total_files,
        "map_index_html_bytes": map_html_path.stat().st_size,
        "papers_index_html_bytes": papers_html_path.stat().st_size,
        "map_preview_links_rendered": link_rows_rendered,
        "map_preview_capped": 'data-map-preview-banner="capped"' in map_html,
        "papers_rows_rendered": papers_rows_rendered,
    }


def _benchmark_git_clones(papers_root: Path, git_dir: Path) -> dict[str, Any]:
    seed_repo = git_dir / "seed_work"
    bare_repo = git_dir / "bare.git"
    seed_repo.mkdir(parents=True, exist_ok=True)

    _exec_measured(["git", "init", "-b", "main"], cwd=seed_repo)
    _exec_measured(["git", "config", "user.name", "Benchmark Runner"], cwd=seed_repo)
    _exec_measured(["git", "config", "user.email", "benchmark"], cwd=seed_repo)
    (seed_repo / "README.md").write_text("# Synthetic scale benchmark repository\n", encoding="utf-8")
    shutil.copytree(papers_root, seed_repo / "papers")
    _exec_measured(["git", "add", "."], cwd=seed_repo)
    _exec_measured(["git", "commit", "-m", "Add synthetic format-0.2 benchmark entries"], cwd=seed_repo)

    _exec_measured(["git", "clone", "--bare", str(seed_repo), str(bare_repo)])
    _exec_measured(["git", "-C", str(bare_repo), "config", "uploadpack.allowFilter", "true"])
    _exec_measured(["git", "-C", str(bare_repo), "config", "uploadpack.allowAnySHA1InWant", "true"])
    _exec_measured(["git", "-C", str(bare_repo), "repack", "-ad"])
    shutil.rmtree(seed_repo)

    bare_bytes, _ = _dir_stats(bare_repo)
    bare_uri = bare_repo.resolve().as_uri()

    variants = {
        "full": ["git", "clone", bare_uri],
        "blobless": ["git", "clone", "--filter=blob:none", bare_uri],
        "blobless_sparse": ["git", "clone", "--filter=blob:none", "--sparse", bare_uri],
    }
    results: dict[str, Any] = {"bare_repo_bytes": bare_bytes}
    for name, base_cmd in variants.items():
        dest = git_dir / f"clone_{name}"
        res = _exec_measured([*base_cmd, str(dest)])
        dot_git_bytes, _ = _dir_stats(dest / ".git")
        total_bytes, total_files = _dir_stats(dest)
        results[name] = {
            "wall_s": round(res["wall_s"], 4),
            "peak_rss_bytes": res["peak_rss_bytes"],
            "git_dir_bytes": dot_git_bytes,
            "total_clone_bytes": total_bytes,
            "worktree_files": total_files - _dir_stats(dest / ".git")[1],
        }
    return results


def run_benchmark(
    *,
    n_papers: int = 1000,
    ot_dir: Path = DEFAULT_OT_DIR,
    check_sample: int | None = None,
    seed: int = 209,
    keep_tmp: bool = False,
) -> dict[str, Any]:
    """Run the full synthetic scale benchmark inside a temporary directory."""
    if check_sample is None:
        check_sample = min(20, max(1, n_papers // 5))
    env = _subprocess_env()
    pool = _load_term_pool(REPO_ROOT)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="a4b_kan209_scale_")
    tmp_path = Path(tmp_ctx.name)
    try:
        papers_root = tmp_path / "papers"
        texts_dir = tmp_path / "texts"
        t0_gen = time.perf_counter()
        gen = generate_synthetic_papers(papers_root, texts_dir, n_papers, pool, seed=seed)
        gen_wall_s = time.perf_counter() - t0_gen

        check_stats = _benchmark_check_paper(
            gen["paper_dirs"],
            gen["text_files"],
            n_papers,
            check_sample,
            env,
        )
        export_stats, export_dir = _benchmark_export_site_data(papers_root, ot_dir, tmp_path / "site_work", env)
        web_stats = _benchmark_web_build(export_dir, tmp_path / "site_dist")
        git_stats = _benchmark_git_clones(papers_root, tmp_path / "git_bench")

        summary = {
            "n_papers": n_papers,
            "seed": seed,
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "generation": {
                "wall_s": round(gen_wall_s, 4),
                "total_claims": gen["total_claims"],
                "mean_claims_per_paper": gen["mean_claims_per_paper"],
                "papers_dir_bytes": gen["papers_dir_bytes"],
                "papers_dir_files": gen["papers_dir_files"],
            },
            "check_paper": check_stats,
            "export_site_data": export_stats,
            "web_build": web_stats,
            "git_clone": git_stats,
        }
        if keep_tmp:
            summary["tmp_dir"] = str(tmp_path)
            tmp_ctx._finalizer.detach()  # type: ignore[attr-defined]
        return summary
    finally:
        if not keep_tmp:
            tmp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KAN-209 scale benchmark for 1,000 synthetic format-0.2 papers.")
    parser.add_argument("--n-papers", type=int, default=1000, help="Number of synthetic paper entries (default: 1000).")
    parser.add_argument(
        "--ot-dir",
        type=Path,
        default=DEFAULT_OT_DIR,
        help="Open Targets slice directory for export-site-data (default: tests/fixtures/kan123_open_targets_raw).",
    )
    parser.add_argument(
        "--check-sample",
        type=int,
        default=None,
        help="Cold-start check-paper CLI sample count (default: min(20, max(1, n_papers // 5))).",
    )
    parser.add_argument("--out-json", type=Path, default=None, help="Optional JSON file to write benchmark results.")
    parser.add_argument("--seed", type=int, default=209, help="RNG seed for synthetic entries (default: 209).")
    parser.add_argument("--keep-tmp", action="store_true", help="Preserve temporary benchmark directory on exit.")
    args = parser.parse_args(argv)

    summary = run_benchmark(
        n_papers=args.n_papers,
        ot_dir=args.ot_dir,
        check_sample=args.check_sample,
        seed=args.seed,
        keep_tmp=args.keep_tmp,
    )
    rendered = json.dumps(summary, indent=2)
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
