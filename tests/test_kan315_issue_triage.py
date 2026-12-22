"""KAN-315: Unified daily issue triage, a4b_map.sqlite joining, workflow security, and onboarding hints."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
from typing import Any
import urllib.parse

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from a4b import cli, paper_check_v02, term_proposals, triage_intake  # noqa: E402
from a4b._sqlite import sqlite3  # noqa: E402
from a4b.registry import Registry  # noqa: E402

WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "daily_issue_triage.yml"
PAGES_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pages.yml"
HEALTH_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "health_check.yml"
SKILL_PATH = REPO_ROOT / ".agents" / "skills" / "agents4bio-curate" / "SKILL.md"
JOIN_PATH = REPO_ROOT / "docs" / "JOIN.md"
KAN152_VALID = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
KAN155_PAPER_TEXT = (REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt").read_text(encoding="utf-8")

TEST_SENTINEL_TOKEN = "ghp_syntheticTriageTokenForTests00001"


class _FakeGitHubServer:
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.created_issues: list[dict[str, Any]] = []
        self.patched_issues: list[tuple[int, dict[str, Any]]] = []
        self.next_issue_number = 500
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                per = int(qs.get("per_page", ["100"])[0])
                page = int(qs.get("page", ["1"])[0])
                if path.endswith("/issues"):
                    items = [
                        iss
                        for iss in parent.issues
                        if qs.get("state", ["open"])[0] in ("all", iss.get("state", "open"))
                    ]
                    sliced = items[(page - 1) * per : page * per]
                    payload = json.dumps(sliced).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if path.endswith("/pulls"):
                    items = [
                        pr
                        for pr in parent.pulls
                        if qs.get("state", ["open"])[0] in ("all", pr.get("state", "open"))
                    ]
                    sliced = items[(page - 1) * per : page * per]
                    payload = json.dumps(sliced).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                num = parent.next_issue_number
                parent.next_issue_number += 1
                created = {
                    "number": num,
                    "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{num}",
                    "state": "open",
                    "title": body["title"],
                    "body": body["body"],
                    "labels": [{"name": lbl} for lbl in body.get("labels", [])],
                }
                parent.issues.append(created)
                parent.created_issues.append(created)
                payload = json.dumps(created).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_PATCH(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                num = int(self.path.rstrip("/").split("/")[-1])
                parent.patched_issues.append((num, body))
                for iss in parent.issues:
                    if int(iss.get("number") or 0) == num:
                        iss.update(body)
                        payload = json.dumps(iss).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                self.send_response(404)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else ""
        if host in ("127.0.0.1", "::1"):
            return orig_connect(sock, address)
        raise RuntimeError(f"tests must not touch external network ({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setenv("GITHUB_TOKEN", TEST_SENTINEL_TOKEN)
    monkeypatch.setenv("GH_TOKEN", TEST_SENTINEL_TOKEN)
    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)


def _write_gz(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as gz:
        gz.write(text.encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_synth_registry_repo(root: Path, *, curated_yaml: str | None = None) -> tuple[Path, Path]:
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({"registry_version": "2026.12.ensembl-verified-v0.2", "terms": [], "relations": []}),
        encoding="utf-8",
    )
    terms = [
        {
            "id": "CHEBI:75142",
            "type": "chemical",
            "name": "N-benzyloxycarbonyl-L-leucyl-L-leucyl-L-leucinal",
            "synonyms": ["MG-132"],
        },
        {
            "id": "MONDO:0004975",
            "type": "disease",
            "name": "Alzheimer disease",
            "synonyms": ["AD"],
        },
        {
            "id": "UBERON:0002107",
            "type": "anatomy",
            "name": "liver",
            "synonyms": [],
        },
        {
            "id": "OBI:0000854",
            "type": "assay",
            "name": "western blot assay",
            "synonyms": ["Western blot"],
        },
        {
            "id": "ENSG00000142208",
            "type": "gene",
            "name": "AKT1",
            "taxon": "NCBITaxon:9606",
            "synonyms": ["AKT", "PKB"],
        },
        {
            "id": "ENSG00000105221",
            "type": "gene",
            "name": "AKT2",
            "taxon": "NCBITaxon:9606",
            "synonyms": ["PKBB"],
        },
    ]
    terms_sha = _write_gz(reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in terms) + "\n")
    taxa = [{"id": "NCBITaxon:9606", "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"}]
    taxa_sha = _write_gz(reg_dir / "registry_v1_species_taxa.jsonl.gz", json.dumps(taxa[0]) + "\n")
    orth_header = (
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n"
    )
    orth_sha = _write_gz(reg_dir / "registry_v1_orthologs.tsv.gz", orth_header)
    parents_sha = _write_gz(reg_dir / "registry_v1_parents.tsv.gz", "child_id\tparent_id\trelation\n")
    manifest = {
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": "NCBITaxon:10090",
            "source": "Ensembl Compara",
            "release": "116",
            "relations": 0,
        },
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": parents_sha, "relations": 0},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": taxa_sha},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    if curated_yaml is not None:
        (reg_dir / "curated_synonyms.yaml").write_text(curated_yaml, encoding="utf-8")
    return root, reg_dir


def _make_map_sqlite(db_path: Path, rows: list[tuple[str, str, str, int, int, str]]) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE unresolved_term_candidates("
            "kind TEXT, canonical_label TEXT, sample_label TEXT, "
            "paper_count INTEGER, occurrence_count INTEGER, suggested_action TEXT, "
            "PRIMARY KEY (kind, canonical_label))"
        )
        conn.executemany("INSERT INTO unresolved_term_candidates VALUES (?,?,?,?,?,?)", rows)
        conn.commit()


def test_triage_intake_merges_issues_sqlite_and_separates_buckets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        db_path = tmp_path / "a4b_map.sqlite"
        _make_map_sqlite(
            db_path,
            [
                ("chemical", "bafilomycin a1", "Bafilomycin A1", 5, 19, "registry_term_lookup"),
                ("assay", "custom fluorescence readout", "custom fluorescence readout", 4, 11, "assay_synonym_review"),
                ("chemical", "control", "control", 6, 30, "comparator_or_short_token_review"),
                ("chemical", "mg 132", "MG 132", 3, 7, "registry_term_lookup"),
                ("protein", "akt", "Akt", 2, 5, "disambiguation_review"),
            ],
        )

        issues_raw = [
            # 1. Clean ontology addition (structured comment) matching map candidate
            {
                "number": 101,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/101",
                "state": "open",
                "user": {"login": "oohs"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000001: chemical 'Bafilomycin A1'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC9000001\n"
                    'keys: ["chemical:bafilomycin a1", "chemical:CHEBI:22689"]\n'
                    'items: [{"proposal_type": "new_ontology_term", "target_kind": "chemical", '
                    '"surface_label": "Bafilomycin A1", "pmcid": "PMC9000001", '
                    '"candidate_curie": "CHEBI:22689", '
                    '"official_uri": "https://purl.obolibrary.org/obo/CHEBI_22689"}]\n'
                    "-->\n"
                ),
            },
            # 2. Clean ontology addition via GitHub Issue Form markdown sections
            {
                "number": 102,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/102",
                "state": "open",
                "user": {"login": "contrib2"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000002: pathway_or_process 'autophagy'",
                "body": (
                    "### PMCID\nPMC9000002\n\n"
                    "### Proposal type\nnew_ontology_term\n\n"
                    "### Target kind\npathway_or_process\n\n"
                    "### Surface label\nautophagy\n\n"
                    "### Candidate CURIE\nGO:0006914\n\n"
                    "### Official URI\nhttps://purl.obolibrary.org/obo/GO_0006914\n\n"
                    "### Taxon\n_No response_\n\n"
                    "### Justification\nStandard GO biological process term.\n\n"
                    "### Dedup key\npathway_or_process:autophagy\n"
                ),
            },
            # 3. Already-resolved CURIE -> filtered out and flagged ready to close
            {
                "number": 103,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/103",
                "state": "open",
                "user": {"login": "oohs"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000003: disease 'Alzheimer dementia'",
                "body": (
                    "### PMCID\nPMC9000003\n\n"
                    "### Proposal type\nnew_ontology_term\n\n"
                    "### Target kind\ndisease\n\n"
                    "### Surface label\nAlzheimer dementia\n\n"
                    "### Candidate CURIE\nMONDO:0004975\n\n"
                    "### Justification\nDisease entry.\n"
                ),
            },
            # 4. Already-resolved normalized label -> filtered out and flagged ready to close
            {
                "number": 104,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/104",
                "state": "open",
                "user": {"login": "contrib3"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000004: chemical 'MG 132'",
                "body": (
                    "### PMCID\nPMC9000004\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\nchemical\n\n"
                    "### Surface label\nMG 132\n\n"
                    "### Candidate CURIE\nCHEBI:75142\n\n"
                    "### Justification\nProteasome inhibitor alias.\n"
                ),
            },
            # 5. Valid curated synonym addition (not yet in registry, >4 chars)
            {
                "number": 105,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/105",
                "state": "open",
                "user": {"login": "oohs"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000005: chemical 'Z-LLL-CHO'",
                "body": (
                    "### PMCID\nPMC9000005\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\nchemical\n\n"
                    "### Surface label\nZ-LLL-CHO\n\n"
                    "### Candidate CURIE\nCHEBI:75142\n\n"
                    "### Justification\nPeptide aldehyde alias for MG-132.\n"
                ),
            },
            # 6. Mismatched prefix CURIE -> routed to needs_human_review
            {
                "number": 106,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/106",
                "state": "open",
                "user": {"login": "contrib4"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9000006: disease 'mistyped'",
                "body": (
                    "### PMCID\nPMC9000006\n\n"
                    "### Proposal type\nnew_ontology_term\n\n"
                    "### Target kind\ndisease\n\n"
                    "### Surface label\nmistyped term\n\n"
                    "### Candidate CURIE\nCHEBI:99999\n\n"
                    "### Justification\nWrong ontology prefix.\n"
                ),
            },
            # 7. Data-reader handback issue
            {
                "number": 107,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/107",
                "state": "open",
                "user": {"login": "contrib5"},
                "labels": [{"name": "data-handback"}],
                "title": "Blocked: PMC9000007 UNSUPPORTED_FORMAT_OR_REPO (.pzfx)",
                "body": (
                    "outcome: UNSUPPORTED_FORMAT_OR_REPO\n"
                    "file_ext: .pzfx\n"
                    "repo_domain: zenodo.org\n"
                    "sample_url: https://zenodo.org/records/1234567/files/data.pzfx\n"
                ),
            },
            # 8. Paper concern / format bug issue
            {
                "number": 108,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/108",
                "state": "open",
                "user": {"login": "contrib6"},
                "labels": [{"name": "paper-concern"}],
                "title": "[Paper concern] PMC9000008 misread figure",
                "body": "### Paper ID / PMC ID\nPMC9000008\n\n### What is wrong\nmisread figure\n",
            },
            # 9. Pull request object mixed into /issues list must be ignored
            {
                "number": 109,
                "state": "open",
                "pull_request": {"url": "https://api.github.com/repos/Harlan144/Agents4Bio/pulls/109"},
                "title": "PR disguised in issues feed",
                "body": "",
            },
            # 10. Existing rolling summary issue must not be triaged as an input
            {
                "number": 110,
                "state": "open",
                "labels": [{"name": triage_intake.SUMMARY_LABEL}],
                "title": triage_intake.SUMMARY_TITLE,
                "body": f"# Intake Triage Summary\n{triage_intake.SUMMARY_MARKER}\n",
            },
        ]

        prs_raw = [
            {
                "number": 201,
                "html_url": "https://github.com/Harlan144/Agents4Bio/pull/201",
                "state": "open",
                "title": "PMC9000010: stale needs-owner PR",
                "user": {"login": "contrib7"},
                "labels": [{"name": "needs-owner"}],
                "updated_at": "2026-12-01T00:00:00Z",
            },
            {
                "number": 202,
                "html_url": "https://github.com/Harlan144/Agents4Bio/pull/202",
                "state": "open",
                "title": "PMC9000011: fresh needs-owner PR",
                "user": {"login": "contrib8"},
                "labels": [{"name": "needs-owner"}],
                "updated_at": "2026-12-12T20:00:00Z",
            },
        ]

        map_rows = triage_intake.load_unresolved_candidates_from_sqlite(db_path)
        ref_now = datetime(2026, 12, 13, 0, 0, 0, tzinfo=timezone.utc)
        report = triage_intake.triage_intake(
            issues=issues_raw,
            map_candidates=map_rows,
            prs=prs_raw,
            reg=reg,
            repo_root=synth_repo,
            repo="Harlan144/Agents4Bio",
            now=ref_now,
        )

        counts = report["counts"]
        assert counts["open_issues_total"] == 8
        assert counts["term_proposal_issues"] == 6
        assert counts["already_resolved_issues"] == 2
        assert counts["data_reader_handbacks"] == 1
        assert counts["format_and_bug_issues"] == 1
        assert counts["needs_owner_prs"] == 2
        assert counts["stale_needs_owner_prs"] == 1
        assert counts["map_candidates_already_resolved"] == 1

        resolved_nums = [r["number"] for r in report["already_resolved_issues"]]
        assert resolved_nums == [103, 104]
        assert all(r["status"] == "already-resolved / ready to close" for r in report["already_resolved_issues"])

        clean_by_key = {r["dedup_key"]: r for r in report["clean_ontology_additions"]}
        assert set(clean_by_key) == {
            "chemical:bafilomycin a1",
            "pathway_or_process:autophagy",
            "chemical:z lll cho",
        }
        bafil = clean_by_key["chemical:bafilomycin a1"]
        assert bafil["sources"] == "issue+map_sqlite"
        assert bafil["effective_paper_count"] == 6
        assert bafil["disposition"] == "ontology_addition_ready"
        assert bafil["candidate_curies"] == ["CHEBI:22689"]
        assert bafil["rank"] == 1
        assert clean_by_key["pathway_or_process:autophagy"]["disposition"] == "ontology_addition_ready"
        assert clean_by_key["chemical:z lll cho"]["disposition"] == "curated_synonym_ready"

        assert report["curated_synonyms_patch"] == {
            "schema_version": "0.1",
            "synonyms": [{"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["Z-LLL-CHO"]}],
        }

        review_by_key = {r["dedup_key"]: r for r in report["needs_human_review"]}
        assert "chemical:control" in review_by_key
        assert review_by_key["chemical:control"]["disposition"] == "reject_blocklist"
        assert "assay:custom fluorescence readout" in review_by_key
        assert review_by_key["assay:custom fluorescence readout"]["disposition"] == "free_form_or_custom_assay"
        assert "protein:akt" in review_by_key
        assert review_by_key["protein:akt"]["disposition"] == "paralog_or_short_gene_ambiguity"
        assert "disease:mistyped term" in review_by_key
        assert review_by_key["disease:mistyped term"]["disposition"] == "invalid_or_mismatched_curie"

        # Ranked order: control (6 papers) > custom fluorescence readout (4 papers) > akt (2 papers) > mistyped (1)
        review_keys = [r["dedup_key"] for r in report["needs_human_review"]]
        assert review_keys.index("chemical:control") < review_keys.index("assay:custom fluorescence readout")
        assert review_keys.index("assay:custom fluorescence readout") < review_keys.index("protein:akt")

        hb = report["data_reader_handbacks"][0]
        assert hb["number"] == 107
        assert hb["pmcid"] == "PMC9000007"
        assert hb["file_ext"] == ".pzfx"
        assert hb["repo_domain"] == "zenodo.org"

        fb = report["format_and_bug_issues"][0]
        assert fb["number"] == 108
        assert fb["category"] == "paper-concern"
        assert fb["pmcid"] == "PMC9000008"

        assert report["needs_owner_prs"][0]["number"] == 201
        assert report["needs_owner_prs"][0]["stale"] is True
        assert report["needs_owner_prs"][1]["number"] == 202
        assert report["needs_owner_prs"][1]["stale"] is False

        # Deterministic Markdown and JSON rendering
        md1 = triage_intake.render_intake_markdown(report)
        md2 = triage_intake.render_intake_markdown(report)
        assert md1 == md2
        assert "Bafilomycin A1" in md1
        assert "already-resolved / ready to close" in md1
        assert "custom fluorescence readout" in md1
        assert ".pzfx" in md1
        assert triage_intake.SUMMARY_MARKER in md1
    finally:
        reg.close()


def test_triage_intake_cli_script_and_fail_loud_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "cli_repo")
    empty_papers = tmp_path / "papers"
    empty_papers.mkdir()
    orig_load = Registry.load.__func__
    issues_path = tmp_path / "issues.json"
    issues_path.write_text(
        json.dumps([
            {
                "number": 12,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/12",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC7000001: cell_type 'synthetic Purkinje subtype'",
                "body": (
                    "### PMCID\nPMC7000001\n\n"
                    "### Proposal type\nnew_ontology_term\n\n"
                    "### Target kind\ncell_type\n\n"
                    "### Surface label\nsynthetic Purkinje subtype\n\n"
                    "### Candidate CURIE\nCL:9999121\n\n"
                    "### Justification\nCell Ontology term.\n"
                ),
            }
        ]),
        encoding="utf-8",
    )
    db_path = tmp_path / "a4b_map.sqlite"
    _make_map_sqlite(db_path, [("assay", "homebuilt luminometer", "homebuilt luminometer", 2, 4, "assay_synonym_review")])

    md_out = tmp_path / "triage.md"
    json_out = tmp_path / "triage.json"
    with monkeypatch.context() as mp:
        mp.delenv("A4B_REGISTRY_INDEX", raising=False)
        mp.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: orig_load(cls, repo_root=synth_repo)))
        rc = cli.main([
            "triage-intake",
            "--issues-json",
            str(issues_path),
            "--map-sqlite",
            str(db_path),
            "--papers-root",
            str(empty_papers),
            "--format",
            "json",
            "--markdown-out",
            str(md_out),
            "--json-out",
            str(json_out),
        ])
        assert rc == 0
        out_json = json.loads(capsys.readouterr().out)
        assert out_json["counts"]["clean_ontology_additions"] == 1
        assert out_json["counts"]["needs_human_review"] == 1
        assert out_json["review_conflicts_digest"]["aggregate_review_conflicts"]["contributors_evaluated"] == 0
        assert json.loads(json_out.read_text(encoding="utf-8")) == out_json
        assert "synthetic Purkinje subtype" in md_out.read_text(encoding="utf-8")

        # Fail loudly on missing sqlite, corrupt sqlite, missing table, missing JSON, malformed JSON, and symlinks
        missing_db = tmp_path / "missing.sqlite"
        assert cli.main(["triage-intake", "--issues-json", str(issues_path), "--map-sqlite", str(missing_db), "--papers-root", str(empty_papers)]) == 1
        assert "not found" in capsys.readouterr().err

        corrupt_db = tmp_path / "corrupt.sqlite"
        corrupt_db.write_bytes(b"not a sqlite database")
        assert cli.main(["triage-intake", "--issues-json", str(issues_path), "--map-sqlite", str(corrupt_db), "--papers-root", str(empty_papers)]) == 1
        assert "failed reading" in capsys.readouterr().err

        wrong_table_db = tmp_path / "wrong_table.sqlite"
        with sqlite3.connect(wrong_table_db) as conn:
            conn.execute("CREATE TABLE other_table(x TEXT)")
        assert cli.main(["triage-intake", "--issues-json", str(issues_path), "--map-sqlite", str(wrong_table_db), "--papers-root", str(empty_papers)]) == 1
        assert "unresolved_term_candidates" in capsys.readouterr().err

        missing_json = tmp_path / "missing.json"
        assert cli.main(["triage-intake", "--issues-json", str(missing_json), "--papers-root", str(empty_papers)]) == 1
        assert "not found" in capsys.readouterr().err

        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        assert cli.main(["triage-intake", "--issues-json", str(bad_json), "--papers-root", str(empty_papers)]) == 1
        assert "invalid JSON" in capsys.readouterr().err

        sym_json = tmp_path / "sym.json"
        sym_json.symlink_to(issues_path)
        assert cli.main(["triage-intake", "--issues-json", str(sym_json), "--papers-root", str(empty_papers)]) == 1
        assert "symlink" in capsys.readouterr().err

    # Thin script entrypoint works in isolated mode (-I) with offline inputs and preserves A4B_REGISTRY_INDEX
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "scripts" / "triage_intake.py"),
            "--issues-json",
            str(issues_path),
            "--map-sqlite",
            str(db_path),
            "--papers-root",
            str(empty_papers),
            "--json",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    sub_json = json.loads(proc.stdout)
    assert sub_json["counts"]["clean_ontology_additions"] == 1
    assert sub_json["counts"]["needs_human_review"] == 1
    assert sub_json["review_conflicts_digest"]["aggregate_review_conflicts"]["contributors_evaluated"] == 0


def test_triage_intake_security_escaping_leak_guard_and_rolling_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "sec_repo")
    orig_load = Registry.load.__func__
    srv = _FakeGitHubServer()
    monkeypatch.setattr(term_proposals, "GITHUB_API", srv.origin)
    monkeypatch.setattr(term_proposals, "_ALLOWED_GITHUB_SCHEMES", ("https", "http"))
    monkeypatch.setattr(triage_intake, "GITHUB_API", srv.origin)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: orig_load(cls, repo_root=synth_repo)))
    try:
        # Untrusted issue with HTML comment break, @mention, #issue ref, and pipe injection
        srv.issues = [
            {
                "number": 77,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/77",
                "state": "open",
                "user": {"login": "attacker"},
                "labels": [{"name": "bug"}],
                "title": "@everyone #999 | <script>alert(1)</script> -->",
                "body": "format issue",
            }
        ]
        # Allow local http for open_or_update_summary_issue in this test
        orig_write = triage_intake._github_write_json

        def local_write(method: str, url: str, payload: dict[str, Any]) -> Any:
            import urllib.request

            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method=method,
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        monkeypatch.setattr(triage_intake, "_github_write_json", local_write)
        empty_papers = tmp_path / "papers"
        empty_papers.mkdir()

        # 1. First run creates ONE rolling summary issue
        assert cli.main([
            "triage-intake",
            "--repo",
            "Harlan144/Agents4Bio",
            "--papers-root",
            str(empty_papers),
            "--include-needs-owner-prs",
            "--open-or-update-summary",
        ]) == 0
        assert len(srv.created_issues) == 1
        assert len(srv.patched_issues) == 0
        body = srv.created_issues[0]["body"]
        assert "&#64;everyone" in body and "@everyone" not in body
        assert "&#35;999" in body
        assert "<script>" not in body and "&lt;script&gt;" in body
        assert "&#124;" in body
        assert triage_intake.SUMMARY_MARKER in body

        # 2. Second run with unchanged inputs does not create a duplicate or patch needlessly
        assert cli.main([
            "triage-intake",
            "--repo",
            "Harlan144/Agents4Bio",
            "--papers-root",
            str(empty_papers),
            "--open-or-update-summary",
        ]) == 0
        assert len(srv.created_issues) == 1
        assert len(srv.patched_issues) == 0

        # 3. Third run after a new issue opens PATCHes the same rolling issue instead of creating another
        srv.issues.append({
            "number": 78,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/78",
            "state": "open",
            "user": {"login": "oohs"},
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC8888888: chemical 'Rapamycin'",
            "body": (
                "### PMCID\nPMC8888888\n\n"
                "### Proposal type\nnew_ontology_term\n\n"
                "### Target kind\nchemical\n\n"
                "### Surface label\nRapamycin\n\n"
                "### Candidate CURIE\nCHEBI:9168\n\n"
                "### Justification\nAdd rapamycin.\n"
            ),
        })
        assert cli.main([
            "triage-intake",
            "--repo",
            "Harlan144/Agents4Bio",
            "--papers-root",
            str(empty_papers),
            "--open-or-update-summary",
        ]) == 0
        assert len(srv.created_issues) == 1
        assert len(srv.patched_issues) == 1
        assert srv.patched_issues[0][0] == srv.created_issues[0]["number"]
        assert "Rapamycin" in srv.patched_issues[0][1]["body"]

        # 4. Leak-shaped contributor text does NOT abort triage; offending fields are withheld,
        # issue number is named, and non-contributor leaks still fail loudly.
        sample_home_path = "/" + "Users" + "/alice"
        leaked_json = tmp_path / "leaked.json"
        leaked_json.write_text(
            json.dumps([
                {
                    "number": 99,
                    "state": "open",
                    "labels": [{"name": "bug"}],
                    "title": f"token {TEST_SENTINEL_TOKEN}",
                    "body": "x",
                },
                {
                    "number": 100,
                    "state": "open",
                    "labels": [{"name": "bug"}],
                    "title": "Bearer token docs unclear in JOIN.md",
                    "body": "x",
                },
                {
                    "number": 101,
                    "state": "open",
                    "labels": [{"name": "data-handback"}],
                    "title": f"crashes on {sample_home_path}/papers/PMC1234567",
                    "body": f"file_ext: .rds repo_domain: zenodo.org sample_url: https://zenodo.org{sample_home_path}/f.rds",
                },
            ]),
            encoding="utf-8",
        )
        json_leak_out = tmp_path / "leaked_report.json"
        md_leak_out = tmp_path / "leaked_report.md"
        rc_leak = cli.main([
            "triage-intake",
            "--issues-json",
            str(leaked_json),
            "--papers-root",
            str(empty_papers),
            "--json-out",
            str(json_leak_out),
            "--markdown-out",
            str(md_leak_out),
        ])
        assert rc_leak == 0
        leak_rep = json.loads(json_leak_out.read_text(encoding="utf-8"))
        leak_md = md_leak_out.read_text(encoding="utf-8")
        assert leak_rep["counts"]["excluded_leak_shaped"] == 3
        assert [r["number"] for r in leak_rep["excluded_leak_shaped"]] == [99, 100, 101]
        assert TEST_SENTINEL_TOKEN not in leak_md and sample_home_path not in leak_md and "Bearer token" not in leak_md
        assert "excluded: 3 (leak-shaped text" in leak_md
        assert "issue 99" in leak_md and "issue 100" in leak_md and "issue 101" in leak_md

        # Non-contributor generated text containing a secret STILL fails loudly and scrubs stderr
        clean_json = tmp_path / "clean_for_run_url.json"
        clean_json.write_text("[]", encoding="utf-8")
        rc_own_leak = cli.main([
            "triage-intake",
            "--issues-json",
            str(clean_json),
            "--papers-root",
            str(empty_papers),
            "--run-url",
            f"https://github.com/Harlan144/Agents4Bio/actions/runs/1?t={TEST_SENTINEL_TOKEN}",
        ])
        assert rc_own_leak == 1
        with pytest.raises(term_proposals.TermProposalError):
            triage_intake.render_intake_markdown({
                "repo": "Harlan144/Agents4Bio",
                "run_url": f"https://example.com/{TEST_SENTINEL_TOKEN}",
                "counts": {
                    "open_issues_total": 0,
                    "term_proposal_issues": 0,
                    "already_resolved_issues": 0,
                    "clean_ontology_additions": 0,
                    "needs_human_review": 0,
                    "data_reader_handbacks": 0,
                    "format_and_bug_issues": 0,
                    "needs_owner_prs": 0,
                    "stale_needs_owner_prs": 0,
                    "map_candidates_loaded": 0,
                    "map_candidates_already_resolved": 0,
                },
                "already_resolved_issues": [],
                "clean_ontology_additions": [],
                "needs_human_review": [],
                "data_reader_handbacks": [],
                "format_and_bug_issues": [],
                "needs_owner_prs": [],
            })
        monkeypatch.setattr(triage_intake, "_github_write_json", orig_write)
    finally:
        srv.close()


def test_check_paper_prints_suggest_term_hint_only_when_unresolved_terms_present(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(KAN155_PAPER_TEXT, encoding="utf-8")

    def _stage_entry(name: str, *, resolve_all: bool) -> Path:
        folder = tmp_path / name
        shutil.copytree(KAN152_VALID, folder)
        docs = {
            n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8"))
            for n in ("paper", "experiments", "claims")
        }
        for doc in docs.values():
            doc["schema_version"] = "0.4"
        docs["paper"].update(access_status="open_access_reuse", license="CC-BY-4.0", pmcid="PMC0000001")
        quotes = {
            "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
            "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
            "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
            "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
        }
        for claim in docs["claims"]["claims"]:
            if claim["claim_id"] in quotes:
                claim["locator"]["quote"] = quotes[claim["claim_id"]]
            if resolve_all:
                for role in ("subject", "object"):
                    ent = claim.get(role)
                    if isinstance(ent, dict) and ent.get("kind") in ("rna", "gene", "disease", "phenotype") and not ent.get("id"):
                        ent["id"] = {
                            "rna": "ENSG00000141510",
                            "gene": "ENSG00000141510",
                            "disease": "MONDO:0004975",
                            "phenotype": "MP:0010768",
                        }[ent["kind"]]
                if isinstance(claim.get("object"), dict) and claim["object"].get("kind") == "measured_outcome":
                    claim["object"]["kind"] = "phenotype"
                    claim["object"]["id"] = "MP:0010768"
        if resolve_all:
            for ctx in docs["experiments"]["contexts"]:
                for anat in ctx.get("anatomy") or []:
                    anat["id"] = "UBERON:0002107"
                if isinstance(ctx.get("disease_state"), dict):
                    ctx["disease_state"]["id"] = "MONDO:0004975"
            for exp in docs["experiments"]["experiments"]:
                exp["assay"] = "OBI:0000854"
        docs["experiments"]["models"] = [{
            "model_id": "m_fixture",
            "taxon": "NCBITaxon:9606",
            "perturbations": [],
            "delivery": {"mode": "in_culture"},
            "models_disease": [{
                "disease": {
                    "kind": "disease",
                    "label": "fixture disease A",
                    **({"id": "MONDO:0004975"} if resolve_all else {}),
                },
                "quote": "Fixture cells serve as a model of fixture disease A.",
            }],
        }]
        for k, doc in docs.items():
            (folder / f"{k}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        return folder

    unresolved_dir = _stage_entry("entry_unresolved", resolve_all=False)
    rc_unres = cli.main(["check-paper", str(unresolved_dir), "--text", str(text_file)])
    assert rc_unres == 0
    cap_unres = capsys.readouterr()
    hint_lines = [ln for ln in cap_unres.err.splitlines() if ln.startswith("HINT ")]
    assert len(hint_lines) == 1
    assert f"a4b suggest-term --from-paper {unresolved_dir}" in hint_lines[0]

    # --json output stays strictly valid JSON on stdout while still emitting the HINT on stderr
    rc_json = cli.main(["check-paper", str(unresolved_dir), "--text", str(text_file), "--json"])
    assert rc_json == 0
    cap_json = capsys.readouterr()
    payload = json.loads(cap_json.out)
    assert payload["unresolved_term_count"] > 0
    assert any(ln.startswith("HINT ") and "a4b suggest-term --from-paper" in ln for ln in cap_json.err.splitlines())

    resolved_dir = _stage_entry("entry_resolved", resolve_all=True)
    rc_res = cli.main(["check-paper", str(resolved_dir), "--text", str(text_file)])
    assert rc_res == 0
    cap_res = capsys.readouterr()
    assert "HINT" not in cap_res.out and "HINT" not in cap_res.err

    # Skill file points contributors to `a4b suggest-term --from-paper` and JOIN.md stays < 25,000 bytes
    assert "a4b suggest-term --from-paper" in SKILL_PATH.read_text(encoding="utf-8")
    assert len(JOIN_PATH.read_bytes()) < 25_000


def test_daily_issue_triage_workflow_security_and_pin_invariants() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)

    assert "pull_request" not in raw
    assert "pull_request_target" not in raw
    assert "secrets." not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert len(triggers["schedule"]) == 1 and "cron" in triggers["schedule"][0]
    assert wf["permissions"] == {}
    assert set(wf["jobs"]) == {"triage"}

    job = wf["jobs"]["triage"]
    assert job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read", "issues": "write", "pull-requests": "read"}

    pages_wf = yaml.safe_load(PAGES_WORKFLOW_PATH.read_text(encoding="utf-8"))
    health_wf = yaml.safe_load(HEALTH_WORKFLOW_PATH.read_text(encoding="utf-8"))
    pinned_shas = {}
    for other_wf in (pages_wf, health_wf):
        for j in other_wf["jobs"].values():
            for s in j["steps"]:
                if "uses" in s:
                    pinned_shas[s["uses"].split("@", 1)[0]] = s["uses"]

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for step in job["steps"]:
        if "uses" in step:
            uses = step["uses"]
            assert sha_pin_re.fullmatch(uses), f"unpinned action {uses!r}"
            action_name = uses.split("@", 1)[0]
            if action_name in pinned_shas:
                assert uses == pinned_shas[action_name]
            if action_name == "actions/checkout":
                assert step.get("with", {}).get("persist-credentials") is False
        if "run" in step:
            assert "${{" not in step["run"], f"raw GitHub expression inside run block: {step['run']}"

    full_run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "scripts/verify_ci_lockfile.py --lockfile requirements/ci-datasets-lock.txt --pyproject pyproject.toml --extras datasets --include-build-system" in full_run
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-datasets-lock.txt" in full_run
    assert "scripts/triage_intake.py" in full_run
    assert "--open-or-update-summary" in full_run
    assert "sha256sum -c a4b_map.sqlite.gz.sha256" in full_run
    assert "a4b_map.sqlite.sha256" not in full_run
    assert '--pattern "a4b_map.sqlite.gz" --pattern "a4b_map.sqlite.gz.sha256"' in full_run
    assert "gzip -dc -- _triage_work/a4b_map.sqlite.gz > _triage_work/a4b_map.sqlite.tmp" in full_run
    assert "release not found|HTTP 404" in full_run
    assert 'exit "$RELEASE_RC"' in full_run


@pytest.mark.parametrize(
    ("mode", "expect_rc", "expect_err", "expect_map_arg"),
    [
        ("valid", 0, "", True),
        ("missing_release_404", 0, "Release map-latest not found", False),
        ("missing_gz", 1, "Missing, empty, or non-regular downloaded release asset", None),
        ("symlink_gz", 1, "Missing, empty, or non-regular downloaded release asset", None),
        ("symlink_sha", 1, "Missing, empty, or non-regular downloaded release asset", None),
        ("bad_checksum_value", 1, "FAILED", None),
        ("bad_checksum_filename", 1, "Malformed checksum file", None),
        ("corrupt_gzip", 1, "gzip", None),
    ],
)
def test_daily_issue_triage_workflow_map_gz_step(
    tmp_path: Path,
    mode: str,
    expect_rc: int,
    expect_err: str,
    expect_map_arg: bool | None,
) -> None:
    wf = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triage_steps = wf["jobs"]["triage"]["steps"]
    step = next(s for s in triage_steps if "scripts/triage_intake.py" in s.get("run", ""))
    script = step["run"]

    payload = b"SQLite format 3\x00synthetic-map-payload"
    gz_bytes = gzip.compress(payload)
    gz_sha = hashlib.sha256(gz_bytes).hexdigest()
    bad_gz_bytes = b"not-a-valid-gzip-stream"
    bad_gz_sha = hashlib.sha256(bad_gz_bytes).hexdigest()

    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    real_gz = assets_dir / "a4b_map.sqlite.gz"
    real_gz.write_bytes(gz_bytes)
    real_sha = assets_dir / "a4b_map.sqlite.gz.sha256"
    real_sha.write_text(f"{gz_sha}  a4b_map.sqlite.gz\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_log = tmp_path / "python_args.txt"
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "$1" = "release" ] && [ "$2" = "view" ]; then\n'
        '  if [ "${STUB_MODE}" = "missing_release_404" ]; then\n'
        '    echo "HTTP 404: release not found" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "release" ] && [ "$2" = "download" ]; then\n'
        '  dest="_triage_work"\n'
        '  case "${STUB_MODE}" in\n'
        '    valid)\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz" "$dest/a4b_map.sqlite.gz"\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz.sha256" "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    missing_gz)\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz.sha256" "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    symlink_gz)\n'
        '      ln -s "${ASSETS_DIR}/a4b_map.sqlite.gz" "$dest/a4b_map.sqlite.gz"\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz.sha256" "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    symlink_sha)\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz" "$dest/a4b_map.sqlite.gz"\n'
        '      ln -s "${ASSETS_DIR}/a4b_map.sqlite.gz.sha256" "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    bad_checksum_value)\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz" "$dest/a4b_map.sqlite.gz"\n'
        f'      printf "%s  a4b_map.sqlite.gz\\n" "{"0" * 64}" > "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    bad_checksum_filename)\n'
        '      cp "${ASSETS_DIR}/a4b_map.sqlite.gz" "$dest/a4b_map.sqlite.gz"\n'
        f'      printf "%s  a4b_map.sqlite\\n" "{gz_sha}" > "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        '    corrupt_gzip)\n'
        '      cp "${ASSETS_DIR}/bad.gz" "$dest/a4b_map.sqlite.gz"\n'
        f'      printf "%s  a4b_map.sqlite.gz\\n" "{bad_gz_sha}" > "$dest/a4b_map.sqlite.gz.sha256"\n'
        "      ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        'echo "unexpected gh args: $*" >&2\n'
        "exit 2\n",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)
    (assets_dir / "bad.gz").write_bytes(bad_gz_bytes)

    py_stub = bin_dir / "python"
    py_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{args_log}"\n',
        encoding="utf-8",
    )
    py_stub.chmod(0o755)

    workdir = tmp_path / "work"
    workdir.mkdir()
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path),
        "GH_REPO": "Harlan144/Agents4Bio",
        "RUN_URL": "https://github.com/Harlan144/Agents4Bio/actions/runs/1",
        "STUB_MODE": mode,
        "ASSETS_DIR": str(assets_dir),
    }
    res = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = res.stdout + res.stderr
    assert res.returncode == expect_rc, f"mode={mode} rc={res.returncode} out={combined!r}"
    if expect_err:
        assert expect_err.lower() in combined.lower(), f"mode={mode} out={combined!r}"
    if expect_map_arg is None:
        assert not args_log.exists(), f"mode={mode} unexpectedly invoked python"
        assert not (workdir / "_triage_work" / "a4b_map.sqlite").exists()
    elif expect_map_arg:
        argv = args_log.read_text(encoding="utf-8").splitlines()
        assert "--map-sqlite" in argv
        assert "_triage_work/a4b_map.sqlite" in argv
        db_out = workdir / "_triage_work" / "a4b_map.sqlite"
        assert db_out.is_file() and not db_out.is_symlink()
        assert db_out.read_bytes() == payload
        assert not (workdir / "_triage_work" / "a4b_map.sqlite.gz").exists()
        assert not (workdir / "_triage_work" / "a4b_map.sqlite.tmp").exists()
    else:
        argv = args_log.read_text(encoding="utf-8").splitlines()
        assert "--map-sqlite" not in argv


def test_triage_intake_hardening_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "hardening_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        # 1. Unknown/injected target_kind + embedded newlines stay out of clean additions and escape safely in Markdown
        injected_kind = "chem`|@everyone #999|<script>alert(1)</script>|x"
        ok_curie, why_curie = triage_intake._validate_clean_curie_for_kind(
            "CHEBI:22689", injected_kind, taxon=None, reg=reg
        )
        assert not ok_curie and "unsupported target kind" in why_curie

        issues_b1_b4 = [
            {
                "number": 10,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/10",
                "state": "open",
                "user": {"login": "contrib"},
                "labels": [{"name": "bug"}],
                "title": triage_intake.SUMMARY_TITLE,
                "body": f"Quoting {triage_intake.SUMMARY_MARKER} in a user bug report.",
            },
            {
                "number": 301,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/301",
                "state": "open",
                "user": {"login": "contrib"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300001: injected kind",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC9300001\n"
                    f'items: [{{"proposal_type": "new_ontology_term", "target_kind": {json.dumps(injected_kind)}, '
                    '"surface_label": "NovelDrug\\n## InjectedSection\\r\\n|fake|", '
                    '"pmcid": "PMC9300001", "candidate_curie": "CHEBI:22689"}]\n'
                    "-->\n"
                ),
            },
            # Kind-mismatched existing registry CURIE must NOT be marked already-resolved
            {
                "number": 302,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/302",
                "state": "open",
                "user": {"login": "contrib"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300002: disease 'Novel Syndrome'",
                "body": (
                    "### PMCID\nPMC9300002\n\n"
                    "### Proposal type\nnew_ontology_term\n\n"
                    "### Target kind\ndisease\n\n"
                    "### Surface label\nNovel Syndrome\n\n"
                    "### Candidate CURIE\nCHEBI:75142\n\n"
                    "### Justification\nWrong CURIE kind on disease proposal.\n"
                ),
            },
            # Cross-kind gene + protein synonym collisions for different genes must route to review, not crash
            {
                "number": 303,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/303",
                "state": "open",
                "user": {"login": "u1"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300003: gene 'SharedAlias5'",
                "body": (
                    "### PMCID\nPMC9300003\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\ngene\n\n"
                    "### Surface label\nSharedAlias5\n\n"
                    "### Candidate CURIE\nENSG00000142208\n\n"
                    "### Taxon\nNCBITaxon:9606\n\n"
                    "### Justification\nGene alias.\n"
                ),
            },
            {
                "number": 304,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/304",
                "state": "open",
                "user": {"login": "u2"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300004: protein 'SharedAlias5'",
                "body": (
                    "### PMCID\nPMC9300004\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\nprotein\n\n"
                    "### Surface label\nSharedAlias5\n\n"
                    "### Candidate CURIE\nENSG00000105221\n\n"
                    "### Taxon\nNCBITaxon:9606\n\n"
                    "### Justification\nProtein alias.\n"
                ),
            },
            # Cross-bucket synonym collision with slightly different canonical normalization (comma vs plain)
            {
                "number": 305,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/305",
                "state": "open",
                "user": {"login": "u3"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300005: gene 'DualTagX'",
                "body": (
                    "### PMCID\nPMC9300005\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\ngene\n\n"
                    "### Surface label\nDualTagX\n\n"
                    "### Candidate CURIE\nENSG00000142208\n\n"
                    "### Taxon\nNCBITaxon:9606\n\n"
                    "### Justification\nAlias 1.\n"
                ),
            },
            {
                "number": 306,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/306",
                "state": "open",
                "user": {"login": "u4"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9300006: rna 'DualTagX'",
                "body": (
                    "### PMCID\nPMC9300006\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\nrna\n\n"
                    "### Surface label\nDualTagX\n\n"
                    "### Candidate CURIE\nENSG00000142208\n\n"
                    "### Taxon\nNCBITaxon:9606\n\n"
                    "### Justification\nSame gene, should deduplicate cleanly.\n"
                ),
            },
            # JSON-quoted handback keys
            {
                "number": 307,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/307",
                "state": "open",
                "user": {"login": "contrib"},
                "labels": [{"name": "data-handback"}],
                "title": "Blocked: PMC9300007 UNSUPPORTED_FORMAT_OR_REPO",
                "body": (
                    '{"outcome": "UNSUPPORTED_FORMAT_OR_REPO", '
                    '"verified_facts": {"file_ext": ".rds", "repo_domain": "figshare.com", '
                    '"sample_url": "https://figshare.com/ndownloader/files/123"}}'
                ),
            },
            # Real rolling summary issue (with intake-triage label)
            {
                "number": 500,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/500",
                "state": "open",
                "user": {"login": "github-actions[bot]"},
                "labels": [{"name": triage_intake.SUMMARY_LABEL}],
                "title": triage_intake.SUMMARY_TITLE,
                "body": f"# Intake Triage Summary\n{triage_intake.SUMMARY_MARKER}\n",
            },
        ]

        report = triage_intake.triage_intake(
            issues=issues_b1_b4,
            reg=reg,
            repo_root=synth_repo,
            repo="Harlan144/Agents4Bio",
        )
        # Issue #10 was NOT treated as the summary issue; #500 was excluded as summary
        assert report["counts"]["open_issues_total"] == 8
        assert report["counts"]["already_resolved_issues"] == 0
        assert report["counts"]["clean_ontology_additions"] == 1
        assert report["clean_ontology_additions"][0]["sample_label"] == "DualTagX"
        assert report["curated_synonyms_patch"]["synonyms"] == [
            {"id": "ENSG00000142208", "type": "gene", "add_synonyms": ["DualTagX"]}
        ]

        review_dispositions = {r["sample_label"]: r["disposition"] for r in report["needs_human_review"]}
        assert review_dispositions["Novel Syndrome"] == "invalid_or_mismatched_curie"
        assert review_dispositions["SharedAlias5"] == "conflicting_candidate_curies"
        assert any(
            r["disposition"] == "unsupported_target_kind"
            for r in report["needs_human_review"]
        )

        hb = report["data_reader_handbacks"][0]
        assert hb["file_ext"] == ".rds"
        assert hb["repo_domain"] == "figshare.com"
        assert hb["sample_url"] == "https://figshare.com/ndownloader/files/123"

        md = triage_intake.render_intake_markdown(report)
        assert "@everyone" not in md and "&#64;everyone" in md
        assert "#999" not in md and "&#35;999" in md
        assert "<script>" not in md and "&lt;script&gt;" in md
        assert "## InjectedSection" not in md
        assert "&#96;" in md

        # Rolling summary update targets #500, never contributor issue #10
        patched: list[int] = []
        orig_write = triage_intake._github_write_json

        def fake_write(method: str, url: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert method == "PATCH"
            num = int(url.rstrip("/").split("/")[-1])
            patched.append(num)
            return {"number": num, "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{num}"}

        monkeypatch.setattr(triage_intake, "_github_write_json", fake_write)
        summary_res = triage_intake.open_or_update_summary_issue(
            "Harlan144/Agents4Bio",
            md,
            issues=issues_b1_b4,
        )
        assert patched == [500]
        assert summary_res["issue_number"] == 500
    finally:
        reg.close()

    # _write_safe_output rejects directories and symlinks cleanly via CLI
    empty_papers = tmp_path / "papers"
    empty_papers.mkdir()
    out_dir = tmp_path / "existing_dir"
    out_dir.mkdir()
    issues_file = tmp_path / "issues.json"
    issues_file.write_text("[]", encoding="utf-8")
    orig_load = Registry.load.__func__
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: orig_load(cls, repo_root=synth_repo)))
    rc_dir = cli.main(["triage-intake", "--issues-json", str(issues_file), "--papers-root", str(empty_papers), "--markdown-out", str(out_dir)])
    assert rc_dir == 1
    assert "triage-intake failed:" in capsys.readouterr().err

    target_file = tmp_path / "keep.txt"
    target_file.write_text("keep", encoding="utf-8")
    sym_out = tmp_path / "sym_out.md"
    sym_out.symlink_to(target_file)
    rc_sym = cli.main(["triage-intake", "--issues-json", str(issues_file), "--papers-root", str(empty_papers), "--markdown-out", str(sym_out)])
    assert rc_sym == 1
    assert "symlink" in capsys.readouterr().err
    assert target_file.read_text(encoding="utf-8") == "keep"


def test_triage_intake_truncation_section_order_and_markdown_neutralization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "trunc_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        long_label = "assay " + "x" * 65_000
        long_meta = json.dumps([{"target_kind": "assay", "surface_label": long_label, "proposal_type": "new_ontology_term"}])
        cands = [
            {
                "kind": "measured_outcome",
                "canonical_label": f"relative expression of marker panel {i}",
                "sample_label": f"relative expression of marker panel {i}",
                "paper_count": 1,
                "occurrence_count": 2,
                "suggested_action": "free_text_curation_review",
            }
            for i in range(400)
        ]
        issues = [
            {
                "number": 3,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "outsider"},
                "title": "[Term proposal] PMC1234567: assay",
                "body": f"<!-- a4b-term-proposal:v1\nitems: {long_meta}\n-->\n",
            },
            {
                "number": 9,
                "state": "open",
                "labels": [{"name": "data-handback"}],
                "user": {"login": "c"},
                "title": "Handback PMC1111111 HANDBACKMARK [fix](https://evil.example/x) ![img](https://evil.example/p.png) GH-12 https://github.com/Harlan144/Agents4Bio/issues/88",
                "body": "file_ext: .rds repo_domain: zenodo.org",
            },
            {
                "number": 10,
                "state": "open",
                "labels": [{"name": "bug"}],
                "user": {"login": "c"},
                "title": "line1\n## InjectedHeading\r\nline2",
                "body": "x",
            },
        ]
        prs = [
            {
                "number": 42,
                "state": "open",
                "labels": [{"name": "needs-owner"}],
                "user": {"login": "c"},
                "title": "PR needing owner PRMARK @everyone #999 | `raw` <script> [l](https://evil.example/a) GH-77",
                "updated_at": "2026-12-01T00:00:00Z",
            },
            {
                "number": 43,
                "state": "open",
                "labels": [{"name": "enhancement"}],
                "user": {"login": "c"},
                "title": "Not a needs-owner PR",
                "updated_at": "2026-12-01T00:00:00Z",
            },
        ]
        rep = triage_intake.triage_intake(
            issues=issues,
            map_candidates=cands,
            prs=prs,
            reg=reg,
            repo_root=synth_repo,
            now=datetime(2026, 12, 13, tzinfo=timezone.utc),
        )
        assert [pr["number"] for pr in rep["needs_owner_prs"]] == [42]
        md = triage_intake.render_intake_markdown(rep)
        assert len(md) <= term_proposals.MAX_ISSUE_BODY_CHARS
        assert "PRMARK" in md and "HANDBACKMARK" in md
        assert md.index("Open `needs-owner` Pull Requests") < md.index("Data-Reader Handbacks")
        assert md.index("Data-Reader Handbacks") < md.index("Needs Human / Concept / Normalization Review")
        assert "more in the artifact" in md
        assert "manual ontology verification needed" in md.lower()

        # Cell cap <= 120 chars (no 65k blob in Markdown) and F4/e04/e09 escaping
        assert "x" * 130 not in md
        assert "](https://evil.example/x)" not in md
        assert "![img](" not in md
        assert "GH-12" not in md and "GH&#45;12" in md
        assert "https://github.com/Harlan144/Agents4Bio/issues/88" not in md
        assert "@everyone" not in md and "&#64;everyone" in md
        assert "<script>" not in md
        assert "## InjectedHeading" not in md
        assert "\n" not in triage_intake._escape_md_prose("a\nb\r\nc")

        # open_or_update_summary_issue: min-issue selection (s03), label-alone rejection (s02), and >65k truncation (s05)
        assert not triage_intake._is_summary_issue({
            "number": 50,
            "labels": [{"name": triage_intake.SUMMARY_LABEL}],
            "title": "Unrelated issue with label",
            "body": "no marker",
        })
        existing_summaries = [
            {
                "number": 50,
                "labels": [{"name": triage_intake.SUMMARY_LABEL}],
                "title": "Unrelated issue with label",
                "body": "no marker",
            },
            {
                "number": 100,
                "labels": [{"name": triage_intake.SUMMARY_LABEL}],
                "title": triage_intake.SUMMARY_TITLE,
                "body": f"old\n{triage_intake.SUMMARY_MARKER}",
            },
            {
                "number": 200,
                "labels": [{"name": triage_intake.SUMMARY_LABEL}],
                "title": triage_intake.SUMMARY_TITLE,
                "body": f"newer\n{triage_intake.SUMMARY_MARKER}",
            },
        ]
        writes: list[tuple[str, str, dict[str, Any]]] = []
        monkeypatch.setattr(
            triage_intake,
            "_github_write_json",
            lambda m, u, p: writes.append((m, u, p)) or {"number": int(u.rstrip("/").split("/")[-1]) if m == "PATCH" else 999},
        )
        res_patch = triage_intake.open_or_update_summary_issue("Harlan144/Agents4Bio", md, issues=existing_summaries)
        assert res_patch["issue_number"] == 100
        assert writes[0][0] == "PATCH" and writes[0][1].endswith("/issues/100")

        oversized_md = "A" * (term_proposals.MAX_ISSUE_BODY_CHARS + 500)
        res_trunc = triage_intake.open_or_update_summary_issue("Harlan144/Agents4Bio", oversized_md, issues=[])
        assert res_trunc["action"] == "created"
        created_body = writes[1][2]["body"]
        assert len(created_body) <= term_proposals.MAX_ISSUE_BODY_CHARS
        assert triage_intake.SUMMARY_MARKER in created_body
    finally:
        reg.close()


def test_triage_intake_edge_cases_pagination_and_mutant_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, reg_dir = _make_synth_registry_repo(tmp_path / "edge_repo")
    # Add a second v1 chemical term + non-human gene + cell_type + wrong-prefix disease record for k03/k04/k05/k10/y04/y05 tests
    extra_terms = [
        {"id": "CHEBI:75142", "type": "chemical", "name": "N-benzyloxycarbonyl-L-leucyl-L-leucyl-L-leucinal", "synonyms": ["MG-132"]},
        {"id": "CHEBI:99999", "type": "chemical", "name": "Synthetic Compound B", "synonyms": []},
        {"id": "MONDO:0004975", "type": "disease", "name": "Alzheimer disease", "synonyms": []},
        {"id": "CL:0000540", "type": "cell_type", "name": "neuron", "synonyms": []},
        {"id": "ENSG00000121879", "type": "gene", "name": "PIK3CA", "taxon": "NCBITaxon:9606", "synonyms": []},
        {"id": "ENSG00000142208", "type": "gene", "name": "AKT_AMBIG", "taxon": "NCBITaxon:9606", "synonyms": []},
        {"id": "ENSG00000105221", "type": "gene", "name": "AKT_AMBIG", "taxon": "NCBITaxon:9606", "synonyms": []},
    ]
    terms_sha = _write_gz(reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in extra_terms) + "\n")
    manifest = yaml.safe_load((reg_dir / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    manifest["snapshot"]["sha256"] = terms_sha
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    reg = Registry.load(repo_root=synth_repo)
    monkeypatch.setattr(
        reg,
        "curated_synonyms",
        lambda: {"CHEBI:75142": {"type": "chemical", "add_synonyms": ["SharedCuratedAlias"]}},
    )
    try:
        # F1 + k05: cross-species gene CURIE (human record vs zebrafish NCBITaxon:7955) must NOT resolve
        ok_same, _ = triage_intake._check_already_resolved(
            reg, kind="gene", label="PIK3CA", candidate_curie="ENSG00000121879",
            taxon="NCBITaxon:7955", proposal_types={"new_ontology_term"},
        )
        assert not ok_same
        ok_diff, _ = triage_intake._check_already_resolved(
            reg, kind="gene", label="pik3ca_zebrafish_alias", candidate_curie="ENSG00000121879",
            taxon="NCBITaxon:7955", proposal_types={"new_ontology_term"},
        )
        assert not ok_diff

        # k03: valid prefix for anatomy ('CL:') but wrong registry type ('cell_type' != 'anatomy') must NOT resolve
        ok_k03, _ = triage_intake._check_already_resolved(
            reg, kind="anatomy", label="novel anatomy", candidate_curie="CL:0000540",
            taxon=None, proposal_types={"new_ontology_term"},
        )
        assert not ok_k03

        # k04: matching registry type ('disease') with disallowed prefix ('CHEBI:') must NOT resolve
        class _PrefixMismatchReg:
            def lookup(self, *a, **k): return []
            def lookup_taxon(self, *a, **k): return []
            def get(self, tid, *a, **k): return {"id": "CHEBI:75142", "type": "disease", "name": "Synthetic Disease", "synonyms": []} if tid == "CHEBI:75142" else None
            def term_types(self): return {"disease", "gene"}
            def has_gene_table(self, *a, **k): return False

        ok_k04, _ = triage_intake._check_already_resolved(
            _PrefixMismatchReg(), kind="disease", label="Novel Syndrome", candidate_curie="CHEBI:75142",
            taxon=None, proposal_types={"new_ontology_term"},
        )
        assert not ok_k04

        # k16: _normalized_registry_matches rejects candidate_curie of mismatched type even when synonym matches
        assert triage_intake._normalized_registry_matches(
            reg, "disease", "MG-132", None, candidate_curie="CHEBI:75142"
        ) == []

        # k06, k09, k10, k11, k13, k14, y02, y03, y06
        assert triage_intake._classify_unified_candidate(
            reg=reg, kind="other", canonical_label="misc", sample_label="misc",
            proposal_types=set(), candidate_curies=set(), taxon=None,
            effective_paper_count=1, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
        )[1] == "reject_other_kind"

        assert triage_intake._classify_unified_candidate(
            reg=reg, kind="gene", canonical_label="akt1", sample_label="AKT1",
            proposal_types={"new_ontology_term"}, candidate_curies={"ENSG00000142208"}, taxon="NCBITaxon:9606",
            effective_paper_count=1, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
        )[1] == "paralog_or_short_gene_ambiguity"

        assert triage_intake._classify_unified_candidate(
            reg=reg, kind="gene", canonical_label="akt_ambig", sample_label="AKT_AMBIG",
            proposal_types={"new_ontology_term"}, candidate_curies=set(), taxon="NCBITaxon:9606",
            effective_paper_count=1, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
        )[1] == "paralog_or_short_gene_ambiguity"

        class _FplxReg:
            def get(self, tid, *a, **k): return {"id": tid, "type": "gene", "name": "ERK"}

        ok_fplx, why_fplx = triage_intake._validate_clean_curie_for_kind(
            "FPLX:ERK", "protein", taxon="NCBITaxon:9606", reg=_FplxReg(),
        )
        assert not ok_fplx and "FPLX protein-family" in why_fplx

        ok_notax, why_notax = triage_intake._validate_clean_curie_for_kind(
            "ENSG00000142208", "gene", taxon=None, reg=reg,
        )
        assert not ok_notax and "requires NCBITaxon" in why_notax

        assert triage_intake._classify_unified_candidate(
            reg=reg, kind="organism", canonical_label="oryza sativa", sample_label="Oryza sativa",
            proposal_types={"species_gene_table"}, candidate_curies={"NCBITaxon:4530"}, taxon="NCBITaxon:4530",
            effective_paper_count=1, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
        )[1] == "species_below_threshold"
        assert triage_intake._classify_unified_candidate(
            reg=reg, kind="organism", canonical_label="oryza sativa", sample_label="Oryza sativa",
            proposal_types={"species_gene_table"}, candidate_curies={"NCBITaxon:4530"}, taxon="NCBITaxon:4530",
            effective_paper_count=2, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
        )[1] == "species_rebuild_ready"

        for bad_syn in ("empty_vector", "MG13", "bad|pipe_syn"):
            assert triage_intake._classify_unified_candidate(
                reg=reg, kind="chemical", canonical_label=bad_syn.lower(), sample_label=bad_syn,
                proposal_types={"synonym_or_alias_for_existing_id"}, candidate_curies={"CHEBI:75142"}, taxon=None,
                effective_paper_count=1, suggested_action="", major_model_taxa=triage_intake.MAJOR_MODEL_ORGANISM_TAXA,
            )[1] == "invalid_or_noisy_synonym"

        # F2 (empty-normalizing term proposal not silently dropped), F8 (overflow cap), p04 (closed issue), y04/y05 (existing curated collision)
        overflow_items = [
            {"proposal_type": "new_ontology_term", "target_kind": "chemical", "surface_label": f"OverflowChem{i}", "candidate_curie": f"CHEBI:{90000 + i}"}
            for i in range(25)
        ]
        issues = [
            {
                "number": 31,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "c"},
                "title": "[Term proposal] PMC1234567: chemical",
                "body": f"<!-- a4b-term-proposal:v1\nitems: {json.dumps([{'target_kind': 'chemical', 'surface_label': '-', 'proposal_type': 'new_ontology_term'}])}\n-->\n",
            },
            {
                "number": 32,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "c"},
                "title": "[Term proposal] PMC1234568: overflow",
                "body": f"<!-- a4b-term-proposal:v1\nitems: {json.dumps(overflow_items)}\n-->\n",
            },
            {
                "number": 33,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "c"},
                "title": "[Term proposal] PMC1234569: colliding curated alias",
                "body": (
                    "### PMCID\nPMC1234569\n\n"
                    "### Proposal type\nsynonym_or_alias_for_existing_id\n\n"
                    "### Target kind\nchemical\n\n"
                    "### Surface label\nSharedCuratedAlias\n\n"
                    "### Candidate CURIE\nCHEBI:99999\n\n"
                    "### Justification\nCollides with curated_synonyms.yaml.\n"
                ),
            },
            {
                "number": 34,
                "state": "closed",
                "labels": [{"name": "bug"}],
                "user": {"login": "c"},
                "title": "Closed issue must be ignored",
                "body": "closed",
            },
        ]
        rep = triage_intake.triage_intake(issues=issues, reg=reg, repo_root=synth_repo)
        assert rep["counts"]["open_issues_total"] == 3
        assert [r["number"] for r in rep["format_and_bug_issues"]] == [31]
        assert rep["counts"]["excluded_overflow_items"] == 5
        assert rep["counts"]["clean_ontology_additions"] == 20
        assert rep["curated_synonyms_patch"]["synonyms"] == []
        review_disp = {r["sample_label"]: r["disposition"] for r in rep["needs_human_review"]}
        assert review_disp["SharedCuratedAlias"] == "conflicting_curated_synonym"
    finally:
        reg.close()

    # s07, s08: _github_write_json host & token guards
    with pytest.raises(triage_intake.IntakeTriageError, match="disallowed GitHub API write URL"):
        triage_intake._github_write_json("POST", "https://evil.example/repos/a/b/issues", {})
    monkeypatch.setattr(triage_intake, "_github_headers", lambda url: {"Accept": "application/vnd.github+json"})
    with pytest.raises(triage_intake.IntakeTriageError, match="GITHUB_TOKEN"):
        triage_intake._github_write_json("POST", "https://api.github.com/repos/a/b/issues", {})

    # F3, p03, p05: pagination shrink + page cap + PR exclusion
    items_800 = [{"number": i, "state": "open", "title": "t", "body": ""} for i in range(1, 801)]

    def fake_shrink_get(url: str) -> list[dict[str, Any]]:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        per, page = int(q["per_page"][0]), int(q["page"][0])
        if per > 6:
            raise term_proposals._ResponseTooLargeError("too large")
        return items_800[(page - 1) * per : page * per]

    monkeypatch.setattr(triage_intake, "_http_get_json", fake_shrink_get)
    got_800 = triage_intake.fetch_open_issues("Harlan144/Agents4Bio")
    assert len(got_800) == 800

    monkeypatch.setattr(
        triage_intake,
        "_http_get_json",
        lambda url: [
            {"number": 1, "state": "open", "title": "iss"},
            {"number": 2, "state": "open", "title": "pr", "pull_request": {"url": "x"}},
        ],
    )
    assert [it["number"] for it in triage_intake.fetch_open_issues("Harlan144/Agents4Bio")] == [1]

    monkeypatch.setattr(
        triage_intake,
        "_http_get_json",
        lambda url: [{"number": i, "state": "open"} for i in range(100)],
    )
    with pytest.raises(triage_intake.IntakeTriageError, match="exceeded"):
        triage_intake.fetch_open_issues("Harlan144/Agents4Bio")


@pytest.mark.parametrize(
    ("issues", "prs"),
    [
        pytest.param(
            [{"number": 5, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "How to use Bearer", "body": "x"}],
            [],
            id="issue_title",
        ),
        pytest.param(
            [{"number": 6, "state": "open", "labels": [{"name": "bearer"}], "user": {"login": "c"}, "title": "Auth docs", "body": "x"}],
            [],
            id="issue_label",
        ),
        pytest.param(
            [],
            [{"number": 7, "state": "open", "labels": [{"name": "needs-owner"}], "user": {"login": "c"}, "title": "Fix OAuth Bearer", "updated_at": "2026-12-01T00:00:00Z"}],
            id="pr_title",
        ),
        pytest.param(
            [{"number": 8, "state": "open", "labels": [{"name": "data-handback"}], "user": {"login": "c"}, "title": "Handback Bearer", "body": "file_ext: .rds repo_domain: zenodo.org"}],
            [],
            id="handback_title",
        ),
        pytest.param(
            [{"number": 9, "state": "open", "labels": [{"name": "term-proposal"}], "user": {"login": "c"}, "title": "[Term proposal] Oxygen bearer", "body": '<!-- a4b-term-proposal:v1\nitems: [{"target_kind": "chemical", "surface_label": "Oxygen bearer", "proposal_type": "new_ontology_term"}]\n-->\n'}],
            [],
            id="term_proposal_label",
        ),
    ],
)
def test_triage_intake_withholds_trailing_bearer_table_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[dict[str, Any]],
    prs: list[dict[str, Any]],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "bearer_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        rep = triage_intake.triage_intake(issues=issues, prs=prs, reg=reg, repo_root=synth_repo)
        assert rep["counts"]["excluded_leak_shaped"] == 1
        md = triage_intake.render_intake_markdown(rep)
        assert "excluded: 1 (leak-shaped text" in md

        withheld_map = triage_intake.triage_intake(
            issues=[],
            map_candidates=[{
                "kind": "chemical",
                "canonical_label": "oxygen bearer",
                "sample_label": "Oxygen Bearer",
                "paper_count": 1,
                "occurrence_count": 1,
                "suggested_action": "",
            }],
            reg=reg,
            repo_root=synth_repo,
        )
        assert withheld_map["counts"]["excluded_leak_shaped"] == 1
        assert withheld_map["excluded_leak_shaped"] == [{"kind": "map_candidate", "number": 1, "withheld_fields": ["map_candidate"]}]
        assert "excluded: 1 (leak-shaped text; map_candidate 1)" in triage_intake.render_intake_markdown(withheld_map)
        with pytest.raises(term_proposals.TermProposalError, match="credential or token-like"):
            triage_intake.render_intake_markdown(dict(rep, repo="o/Bearer secret"))
        with pytest.raises(term_proposals.TermProposalError, match="credential or token-like"):
            triage_intake.triage_intake(issues=[], run_url=f"https://example.com/{TEST_SENTINEL_TOKEN}", reg=reg, repo_root=synth_repo)
    finally:
        reg.close()


@pytest.mark.parametrize(
    ("issues", "prs"),
    [
        pytest.param(
            [{"number": 201, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "A" * 106 + " /home/username", "body": "x"}],
            [],
            id="home_username",
        ),
        pytest.param(
            [{"number": 202, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "A" * 105 + " /home/directory", "body": "x"}],
            [],
            id="home_directory",
        ),
        pytest.param(
            [{"number": 203, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "A" * 107 + " ~/.bash_profile", "body": "x"}],
            [],
            id="tilde_bash_profile",
        ),
        pytest.param(
            [{"number": 204, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "A" * 109 + " /root/nodes", "body": "x"}],
            [],
            id="root_nodes",
        ),
        pytest.param(
            [{"number": 205, "state": "open", "labels": [{"name": "bug"}], "user": {"login": "c"}, "title": "A" * 89 + " 12345+alice@users.noreply.github.com", "body": "x"}],
            [],
            id="github_noreply_email",
        ),
        pytest.param(
            [{"number": 206, "state": "open", "labels": [{"name": "data-handback"}], "user": {"login": "c"}, "title": "A" * 100 + " login.biomed.education", "body": "file_ext: .rds repo_domain: zenodo.org"}],
            [],
            id="education_host",
        ),
        pytest.param(
            [],
            [{"number": 207, "state": "open", "labels": [{"name": "needs-owner"}], "user": {"login": "c"}, "title": "A" * 106 + " /home/username", "updated_at": "2026-12-01T00:00:00Z"}],
            id="pr_home_username",
        ),
        pytest.param(
            [{"number": 208, "state": "open", "labels": [{"name": "-" + "a" * 104}, {"name": "/home/username"}], "user": {"login": "c"}, "title": "Joined labels", "body": "x"}],
            [],
            id="joined_labels",
        ),
        pytest.param(
            [{
                "number": 209,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "c"},
                "title": "[Term proposal] long label",
                "body": (
                    "<!-- a4b-term-proposal:v1\nitems: "
                    + json.dumps([{"target_kind": "chemical", "surface_label": "A" * 95 + " /home/username", "proposal_type": "new_ontology_term", "candidate_curie": "CHEBI:99999"}])
                    + "\n-->\n"
                ),
            }],
            [],
            id="term_reason_trunc",
        ),
    ],
)
def test_triage_intake_withholds_truncated_allowlisted_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[dict[str, Any]],
    prs: list[dict[str, Any]],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "trunc_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        rep = triage_intake.triage_intake(issues=issues, prs=prs, reg=reg, repo_root=synth_repo)
        assert rep["counts"]["excluded_leak_shaped"] == 1
        md = triage_intake.render_intake_markdown(rep)
        assert "excluded: 1 (leak-shaped text" in md
    finally:
        reg.close()


def test_triage_intake_withholds_truncated_map_and_fails_loudly_on_job_owned_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "map_trunc_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        withheld_map = triage_intake.triage_intake(
            issues=[],
            map_candidates=[{
                "kind": "chemical",
                "canonical_label": "truncated path",
                "sample_label": "A" * 106 + " /home/username",
                "paper_count": 1,
                "occurrence_count": 1,
                "suggested_action": "",
            }],
            reg=reg,
            repo_root=synth_repo,
        )
        assert withheld_map["counts"]["excluded_leak_shaped"] == 1
        assert "excluded: 1 (leak-shaped text; map_candidate 1)" in triage_intake.render_intake_markdown(withheld_map)

        clean_rep = triage_intake.triage_intake(issues=[], reg=reg, repo_root=synth_repo)
        with pytest.raises(term_proposals.TermProposalError, match="posix-user-home"):
            triage_intake.render_intake_markdown(dict(clean_rep, repo="o/" + "A" * 104 + " /home/username"))
        with pytest.raises(term_proposals.TermProposalError, match="credential or token-like"):
            triage_intake.triage_intake(issues=[], run_url=f"https://example.com/{TEST_SENTINEL_TOKEN}", reg=reg, repo_root=synth_repo)
    finally:
        reg.close()


@pytest.mark.parametrize(
    ("label", "expected_withheld"),
    [
        ("SK-MEL-29 xenograft growth", 0),
        ("task-specific fMRI activation", 0),
        ("sk-syntheticSecret01", 1),
    ],
)
def test_triage_intake_sk_prefix_boundary_and_map_screening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    expected_withheld: int,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "sk_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        rep = triage_intake.triage_intake(
            issues=[],
            map_candidates=[{
                "kind": "assay",
                "canonical_label": label.lower(),
                "sample_label": label,
                "paper_count": 2,
                "occurrence_count": 3,
                "suggested_action": "assay_synonym_review",
            }],
            reg=reg,
            repo_root=synth_repo,
        )
        assert rep["counts"]["excluded_leak_shaped"] == expected_withheld
        md = triage_intake.render_intake_markdown(rep)
        if expected_withheld == 0:
            assert label in md
        else:
            assert label not in md and "map_candidate 1" in md
    finally:
        reg.close()


@pytest.mark.parametrize(
    "item",
    [
        pytest.param({"target_kind": "c", "surface_label": chr(92) + "Documents and Settings" + chr(92) + "someone", "proposal_type": "new_term"}, id="joined_dedup_key"),
        pytest.param({"target_kind": "c", "surface_label": "fine label", "candidate_curie": chr(92) + "Documents and Settings" + chr(92) + "someone", "proposal_type": "new_term"}, id="joined_curie_key"),
        pytest.param({"target_kind": "disease", "surface_label": "\x00nul", "taxon": "NCBITaxon:9606", "proposal_type": "new_term"}, id="nul_label_disease"),
        pytest.param({"target_kind": "assay", "surface_label": "x\x00y assay", "proposal_type": "new_term"}, id="nul_label_assay"),
    ],
)
def test_triage_intake_withholds_joined_keys_and_nul_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    item: dict[str, Any],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "join_nul_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        iss = {
            "number": 301,
            "state": "open",
            "labels": [],
            "user": {"login": "c"},
            "title": "[Term proposal] test",
            "body": "<!-- a4b-term-proposal:v1\nitems: " + json.dumps([item]) + "\n-->\n",
        }
        rep = triage_intake.triage_intake(issues=[iss], reg=reg, repo_root=synth_repo)
        assert rep["counts"]["excluded_leak_shaped"] == 1
        assert rep["excluded_leak_shaped"][0]["number"] == 301
        md = triage_intake.render_intake_markdown(rep)
        assert "issue 301" in md
    finally:
        reg.close()


def test_triage_intake_nested_metadata_sqlite_error_and_render_safety_net(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "b3_b4_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        nested_issue = {
            "number": 401,
            "state": "open",
            "labels": [],
            "user": {"login": "c"},
            "title": "[Term proposal] nested",
            "body": "<!-- a4b-term-proposal:v1\nitems: " + "[" * 60000 + "\n-->\n",
        }
        rep = triage_intake.triage_intake(issues=[nested_issue], reg=reg, repo_root=synth_repo)
        assert [r["number"] for r in rep["format_and_bug_issues"]] == [401]
        assert rep["format_and_bug_issues"][0]["category"] == "format-or-bug"
        assert "401" in triage_intake.render_intake_markdown(rep)

        def boom(*a: Any, **k: Any) -> list[dict[str, Any]]:
            raise triage_intake.sqlite3.OperationalError("forced lookup failure")

        monkeypatch.setattr(reg, "lookup", boom)
        sql_issue = {
            "number": 402,
            "state": "open",
            "labels": [],
            "user": {"login": "c"},
            "title": "[Term proposal] lookup failure",
            "body": "<!-- a4b-term-proposal:v1\nitems: " + json.dumps([{"target_kind": "disease", "surface_label": "novel condition", "proposal_type": "new_ontology_term"}]) + "\n-->\n",
        }
        rep_sql = triage_intake.triage_intake(issues=[sql_issue], reg=reg, repo_root=synth_repo)
        assert rep_sql["counts"]["excluded_leak_shaped"] == 1
        assert rep_sql["excluded_leak_shaped"][0]["withheld_fields"] == ["sqlite_lookup_error"]

        monkeypatch.undo()
        injected = triage_intake.triage_intake(issues=[], reg=reg, repo_root=synth_repo)
        injected["needs_human_review"].append({
            "rank": 1,
            "kind": "chemical",
            "sample_label": "sk-injectedSecret0001",
            "effective_paper_count": 1,
            "effective_claim_count": 1,
            "issue_numbers": [403],
            "disposition": "missing_curie_unmapped",
            "reason": "test",
        })
        md_safe = triage_intake.render_intake_markdown(injected)
        assert "sk-injectedSecret0001" not in md_safe and "issue 403" in md_safe
    finally:
        reg.close()


def test_triage_intake_withholds_json_escape_only_leaks_and_validates_official_uri(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "json_esc_repo")
    reg = Registry.load(repo_root=synth_repo)
    bs = chr(92)
    tab = chr(9)
    esc_unc = f"{bs}srv\u00e9a\u00e9b"
    tab_unc = f"{bs}srv{tab}share{tab}dir"
    try:
        cases = [
            (
                "general_title",
                {
                    "number": 501,
                    "state": "open",
                    "labels": [],
                    "user": {"login": "c"},
                    "title": f"Bug {esc_unc}",
                    "body": "",
                    "html_url": "https://github.com/o/r/issues/501",
                },
            ),
            (
                "term_surface_label",
                {
                    "number": 502,
                    "state": "open",
                    "labels": [],
                    "user": {"login": "c"},
                    "title": "[Term proposal] unicode backslash",
                    "body": "<!-- a4b-term-proposal:v1\nitems: "
                    + json.dumps([{"target_kind": "disease", "surface_label": esc_unc, "proposal_type": "new_ontology_term"}])
                    + "\n-->\n",
                    "html_url": "https://github.com/o/r/issues/502",
                },
            ),
            (
                "official_uri_tabs_leak",
                {
                    "number": 503,
                    "state": "open",
                    "labels": [],
                    "user": {"login": "c"},
                    "title": "[Term proposal] tabbed uri",
                    "body": "<!-- a4b-term-proposal:v1\nitems: "
                    + json.dumps([{
                        "target_kind": "disease",
                        "surface_label": "okay label",
                        "proposal_type": "new_ontology_term",
                        "official_uri": tab_unc,
                    }])
                    + "\n-->\n",
                    "html_url": "https://github.com/o/r/issues/503",
                },
            ),
        ]
        for _name, iss in cases:
            rep = triage_intake.triage_intake(issues=[iss], reg=reg, repo_root=synth_repo, repo="o/r")
            assert rep["counts"]["excluded_leak_shaped"] == 1
            assert rep["excluded_leak_shaped"][0]["number"] == iss["number"]
            md = triage_intake.render_intake_markdown(rep)
            term_proposals.assert_no_leaks(md, "test json_esc md")
            term_proposals.assert_no_leaks(json.dumps(rep, indent=2) + "\n", "test json_esc json")

        # Direct _row_is_leak_free rejects JSON-escape-only leak rows too
        assert not triage_intake._row_is_leak_free(
            "format_and_bug_issues",
            {"number": 504, "category": "format-or-bug", "pmcid": None, "labels": [], "title": f"Bug {esc_unc}"},
        )

        # Non-leak invalid/tabbed official_uri values are rejected by validate_official_uri; allowlisted URIs pass
        uri_issues = [
            {
                "number": 505,
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "user": {"login": "c"},
                "title": "[Term proposal] uri validation",
                "body": "<!-- a4b-term-proposal:v1\nitems: "
                + json.dumps([
                    {
                        "target_kind": "chemical",
                        "surface_label": "NovelTabUriCompound",
                        "proposal_type": "new_ontology_term",
                        "candidate_curie": "CHEBI:90101",
                        "official_uri": "https://purl.obolibrary.org/obo/CHEBI_90101\tbad",
                    },
                    {
                        "target_kind": "chemical",
                        "surface_label": "NovelHostUriCompound",
                        "proposal_type": "new_ontology_term",
                        "candidate_curie": "CHEBI:90102",
                        "official_uri": "https://evil.example/obo/CHEBI_90102",
                    },
                    {
                        "target_kind": "chemical",
                        "surface_label": "NovelGoodUriCompound",
                        "proposal_type": "new_ontology_term",
                        "candidate_curie": "CHEBI:90103",
                        "official_uri": "https://purl.obolibrary.org/obo/CHEBI_90103",
                    },
                ])
                + "\n-->\n",
                "html_url": "https://github.com/o/r/issues/505",
            }
        ]
        rep_uri = triage_intake.triage_intake(issues=uri_issues, reg=reg, repo_root=synth_repo, repo="o/r")
        by_label = {r["sample_label"]: r["official_uris"] for r in rep_uri["clean_ontology_additions"]}
        assert by_label["NovelTabUriCompound"] == []
        assert by_label["NovelHostUriCompound"] == []
        assert by_label["NovelGoodUriCompound"] == ["https://purl.obolibrary.org/obo/CHEBI_90103"]
    finally:
        reg.close()


def test_triage_intake_bisects_cross_row_and_cross_section_markdown_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "cross_row_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        # Same-section cross-row match spanning two individually clean titles (SSH_CMD_RE)
        same_sec_issues = [
            {
                "number": 5,
                "state": "open",
                "labels": [],
                "user": {"login": "c"},
                "title": "Bug [a@login1 x",
                "body": "",
                "html_url": "https://github.com/o/r/issues/5",
            },
            {
                "number": 6,
                "state": "open",
                "labels": [],
                "user": {"login": "c"},
                "title": "Bug y]$",
                "body": "",
                "html_url": "https://github.com/o/r/issues/6",
            },
            {
                "number": 7,
                "state": "open",
                "labels": [],
                "user": {"login": "c"},
                "title": "Completely innocent bug report",
                "body": "",
                "html_url": "https://github.com/o/r/issues/7",
            },
        ]
        rep = triage_intake.triage_intake(issues=same_sec_issues, reg=reg, repo_root=synth_repo, repo="o/r")
        assert [r["number"] for r in rep["format_and_bug_issues"]] == [5, 7]
        assert rep["counts"]["format_and_bug_issues"] == 2
        assert rep["counts"]["excluded_leak_shaped"] == 1
        assert rep["excluded_leak_shaped"] == [{"kind": "issue", "number": 6, "withheld_fields": ["row"]}]
        md = triage_intake.render_intake_markdown(rep)
        assert "Completely innocent bug report" in md
        assert "excluded: 1 (leak-shaped text; issue 6)" in md
        term_proposals.assert_no_leaks(md, "test cross_row md")
        term_proposals.assert_no_leaks(json.dumps(rep, indent=2) + "\n", "test cross_row json")

        # Cross-section match spanning handbacks and format/bug sections
        cross_sec_issues = [
            {
                "number": 15,
                "state": "open",
                "labels": [{"name": "data-handback"}],
                "user": {"login": "c"},
                "title": "Handback [a@login1 x",
                "body": "file_ext: .rds repo_domain: zenodo.org",
                "html_url": "https://github.com/o/r/issues/15",
            },
            {
                "number": 16,
                "state": "open",
                "labels": [{"name": "bug"}],
                "user": {"login": "c"},
                "title": "Bug y]$",
                "body": "",
                "html_url": "https://github.com/o/r/issues/16",
            },
        ]
        rep_cross = triage_intake.triage_intake(issues=cross_sec_issues, reg=reg, repo_root=synth_repo, repo="o/r")
        assert [r["number"] for r in rep_cross["data_reader_handbacks"]] == [15]
        assert rep_cross["format_and_bug_issues"] == []
        assert rep_cross["counts"]["excluded_leak_shaped"] == 1
        assert rep_cross["excluded_leak_shaped"] == [{"kind": "issue", "number": 16, "withheld_fields": ["row"]}]
        md_cross = triage_intake.render_intake_markdown(rep_cross)
        term_proposals.assert_no_leaks(md_cross, "test cross_sec md")

        # Render-side fallback also bisects cross-row leaks cleanly, while job-owned leaks stay fatal
        direct_rep = triage_intake.triage_intake(issues=[], reg=reg, repo_root=synth_repo, repo="o/r")
        direct_rep["format_and_bug_issues"] = [
            {"number": 21, "category": "format-or-bug", "pmcid": None, "labels": [], "title": "Bug [a@login1 x"},
            {"number": 22, "category": "format-or-bug", "pmcid": None, "labels": [], "title": "Bug y]$"},
        ]
        direct_rep["counts"]["format_and_bug_issues"] = 2
        md_direct = triage_intake.render_intake_markdown(direct_rep)
        assert "excluded: 1 (leak-shaped text; issue 22)" in md_direct
        term_proposals.assert_no_leaks(md_direct, "test direct cross_row md")

        with pytest.raises(term_proposals.TermProposalError):
            triage_intake.render_intake_markdown({**direct_rep, "repo": f"o/{TEST_SENTINEL_TOKEN}"})
    finally:
        reg.close()


@pytest.mark.parametrize(
    ("text", "should_match"),
    [
        ("MY_KEY_sk-syntheticSecret01", True),
        ("X_ghp_1234567890abcdef", True),
        ("FOO_github_pat_abcdef1234", True),
        ("SLACK_xoxb-123456789", True),
        ("sk-syntheticSecret01", True),
        ("SK-MEL-29 xenograft growth", False),
        ("task-specific fMRI activation", False),
        ("task-specific-long-experimental-assay-name", False),
    ],
)
def test_explicit_secret_re_underscore_prefix_and_word_boundary(text: str, should_match: bool) -> None:
    matched = term_proposals._EXPLICIT_SECRET_RE.search(text) is not None
    assert matched is should_match
    if should_match:
        assert "[removed]" in term_proposals.sanitize_error_message(f"failed: {text}")
    else:
        assert text in term_proposals.sanitize_error_message(f"ok: {text}")
