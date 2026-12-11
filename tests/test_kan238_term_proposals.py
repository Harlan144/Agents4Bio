"""KAN-238: Offline falsification tests for `a4b suggest-term`, `curated_synonyms.yaml`, and `triage_term_proposals.py`."""

from __future__ import annotations

import getpass
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import cli, paper_text, registry_release, term_proposals  # noqa: E402
from a4b._sqlite import sqlite3  # noqa: E402
from a4b.registry import Registry, compute_v1_index_plan, load_curated_synonyms, validate_curated_synonyms_doc  # noqa: E402
from scripts import triage_term_proposals as triage  # noqa: E402

SENTINEL_TOKEN = "ghp_SENTINEL0000000000000000000000000000"


class FakeGitHubServer:
    """Minimal local HTTP server on 127.0.0.1 simulating GitHub REST issue & redirect endpoints."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.comments_by_number: dict[int, list[dict[str, Any]]] = {}
        self.redirect_paths: set[str] = set()
        self.fail_status: int | None = None
        self.fail_headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parent.requests.append({
                    "method": "GET",
                    "path": self.path,
                    "user_agent": self.headers.get("User-Agent"),
                    "authorization": self.headers.get("Authorization"),
                })
                parsed = urlsplit(self.path)
                path_only = parsed.path
                query = parse_qs(parsed.query)
                if path_only in parent.redirect_paths:
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example.com/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parent.fail_status is not None:
                    payload = json.dumps({"message": "simulated failure"}).encode("utf-8")
                    self.send_response(parent.fail_status)
                    for hk, hv in parent.fail_headers.items():
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if path_only.endswith("/issues"):
                    per = int(query.get("per_page", ["100"])[0])
                    page = int(query.get("page", ["1"])[0])
                    sliced = parent.issues[(page - 1) * per: page * per]
                    payload = json.dumps(sliced).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if "/issues/" in path_only and path_only.endswith("/comments"):
                    parts = path_only.strip("/").split("/")
                    num = int(parts[-2])
                    per = int(query.get("per_page", ["100"])[0])
                    page = int(query.get("page", ["1"])[0])
                    all_comments = parent.comments_by_number.get(num, [])
                    sliced_comments = all_comments[(page - 1) * per: page * per]
                    payload = json.dumps(sliced_comments).encode("utf-8")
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
def offline_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else ""
        if host in ("127.0.0.1", "::1"):
            return orig_connect(sock, address)
        raise RuntimeError(f"tests must not touch external network ({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL_TOKEN)
    monkeypatch.setenv("GH_TOKEN", SENTINEL_TOKEN)
    for var in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def fake_gh_api(monkeypatch: pytest.MonkeyPatch):
    srv = FakeGitHubServer()
    monkeypatch.setattr(term_proposals, "GITHUB_API", srv.origin)
    monkeypatch.setattr(term_proposals, "_ALLOWED_GITHUB_SCHEMES", ("https", "http"))
    yield srv
    srv.close()


@pytest.fixture(scope="module")
def repo_reg() -> Registry:
    reg = Registry.load(REPO_ROOT)
    yield reg
    reg.close()


def _write_gz(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as f:
        f.write(text.encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_synth_registry_repo(root: Path, *, curated_yaml: str | None = None) -> tuple[Path, Path]:
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    seed = reg_dir / "seed_terms.yaml"
    seed.write_text(
        yaml.safe_dump({"registry_version": "2026.12.ensembl-verified-v0.2", "terms": [], "relations": []}),
        encoding="utf-8",
    )
    terms = [
        {
            "id": "CHEBI:75142",
            "type": "chemical",
            "name": "N-benzyloxycarbonyl-L-leucyl-L-leucyl-L-leucinal",
            "synonyms": ["MG-132", "MG 132"],
        },
        {
            "id": "OBI:0000911",
            "type": "assay",
            "name": "real time reverse-transcription polymerase chain reaction assay",
            "synonyms": ["qRT-PCR"],
        },
        {
            "id": "OBI:0000854",
            "type": "assay",
            "name": "western blot assay",
            "synonyms": ["Western blot"],
        },
        {
            "id": "CL:0000624",
            "type": "cell_type",
            "name": "CD4-positive, alpha-beta T cell",
            "synonyms": [],
        },
        {
            "id": "UBERON:0002107",
            "type": "anatomy",
            "name": "liver",
            "synonyms": [],
        },
        {
            "id": "CHEBI:16865",
            "type": "chemical",
            "name": "gamma-aminobutyric acid",
            "synonyms": ["GABA"],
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
    taxa = [
        {"id": "NCBITaxon:9606", "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"},
    ]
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


def _write_fixture_paper(
    base_dir: Path,
    pmcid: str,
    *,
    access_status: str = "open_access_reuse",
    claims: list[dict[str, Any]] | None = None,
    experiments: list[dict[str, Any]] | None = None,
) -> Path:
    pdir = base_dir / "papers" / pmcid[:7] / pmcid
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "paper.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "paper_id": pmcid,
                "pmcid": pmcid,
                "kind": "research",
                "title": f"Fixture study {pmcid}",
                "year": 2026,
                "journal": "Journal of Fixtures",
                "access_status": access_status,
                "license": "CC-BY-4.0" if access_status == "open_access_reuse" else "free_to_read",
                "retracted": False,
                "provenance": {"contributor": "alice-bio", "agent": "test", "model": "fixture"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pdir / "experiments.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": pmcid,
                "models": [],
                "contexts": [
                    {
                        "context_id": "ctx1",
                        "taxon": "NCBITaxon:9606",
                        "anatomy": [],
                        "cell_type": [],
                        "model_system": "human_cell_line",
                        "sex": "not_reported",
                        "age_or_stage": "not_reported",
                    }
                ],
                "experiments": experiments or [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pdir / "claims.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": pmcid,
                "claims": claims or [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return pdir


# ------------------------------------------------------------------ 1. Already-resolved term refusal


@pytest.mark.parametrize(
    ("kind", "label", "expected_id"),
    [
        ("assay", "Western blot", "OBI:0000854"),
        ("assay", "Immunohistochemistry", "OBI:0001986"),
        ("anatomy", "liver", "UBERON:0002107"),
        ("chemical", "GABA", "CHEBI:16865"),
    ],
)
def test_refuses_already_resolved_terms_with_zero_network_or_gh(
    kind: str,
    label: str,
    expected_id: str,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: repo_reg))
    monkeypatch.setattr(repo_reg, "close", lambda: None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("gh subprocess must not run when term already resolves"),
    )
    rc = cli.main([
        "suggest-term",
        "--pmcid",
        "PMC9999991",
        "--kind",
        kind,
        "--label",
        label,
        "--reason",
        "Testing existing term pre-check",
    ])
    assert rc == 1
    err = capsys.readouterr().err
    assert expected_id in err
    assert fake_gh_api.requests == []


# ------------------------------------------------------------------ 2. free_to_read_no_reuse quote & 9-word overlap


def test_non_reuse_blocks_quotes_quoted_snippets_and_9_word_overlap(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: repo_reg))
    monkeypatch.setattr(repo_reg, "close", lambda: None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("gh must not be called on non-reuse quote violation"),
    )
    cache_dir = tmp_path / "text_cache"
    cache_dir.mkdir()
    pmcid = "PMC9123456"
    (cache_dir / f"{pmcid}.txt").write_text(
        "# Title\n\nTreatment with MG132 markedly inhibited proteasomal degradation of nuclear proteins in primary cells.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("A4B_TEXT_CACHE", str(cache_dir))

    # 2a. --quote is forbidden when access_status defaults fail-closed to free_to_read_no_reuse
    with pytest.raises(term_proposals.TermProposalError, match="--quote is forbidden"):
        term_proposals.suggest_term(
            pmcid=pmcid,
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="CHEBI:75142 lacks unhyphenated MG132.",
            quote="Treatment with MG132 markedly inhibited proteasomal degradation",
            reg=repo_reg,
            dry_run=True,
        )

    # 2b. Quotation-marked multi-word snippet in justification is rejected
    with pytest.raises(term_proposals.TermProposalError, match="quotation-marked"):
        term_proposals.suggest_term(
            pmcid=pmcid,
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason='Paper states "Treatment with MG132 inhibited degradation" in methods.',
            access_status="free_to_read_no_reuse",
            reg=repo_reg,
            dry_run=True,
        )

    # 2c. 9+ consecutive article words in justification are rejected via word_runs
    with pytest.raises(term_proposals.TermProposalError, match=">= 9 consecutive words"):
        term_proposals.suggest_term(
            pmcid=pmcid,
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="We observed that treatment with MG132 markedly inhibited proteasomal degradation of nuclear proteins here.",
            access_status="free_to_read_no_reuse",
            reg=repo_reg,
            dry_run=True,
        )

    # 2d. Paraphrase + sentence_sha256 + short_anchor (<= 8 words) succeeds on free_to_read_no_reuse
    sha = "a" * 64
    res = term_proposals.suggest_term(
        pmcid=pmcid,
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="CHEBI:75142 records MG-132 and MG 132 without the unhyphenated symbol.",
        sentence_sha256=sha,
        short_anchor="Treatment with MG132 markedly inhibited",
        access_status="free_to_read_no_reuse",
        reg=repo_reg,
        dry_run=True,
    )
    assert res["status"] == "dry_run"
    assert sha in res["body"]

    # 2e. --from-paper on a free_to_read_no_reuse paper fails fatally on quote override
    pdir = _write_fixture_paper(
        tmp_path,
        pmcid,
        access_status="free_to_read_no_reuse",
        claims=[
            {
                "claim_id": f"{pmcid}.c01",
                "subject": {"kind": "chemical", "label": "MG132"},
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "apoptosis"},
            }
        ],
    )
    props_file = tmp_path / "props.yaml"
    props_file.write_text(
        yaml.safe_dump({
            "proposals": [{
                "kind": "chemical",
                "label": "MG132",
                "candidate_curie": "CHEBI:75142",
                "reason": "Treatment with MG132 markedly inhibited proteasomal degradation of nuclear proteins.",
            }]
        }),
        encoding="utf-8",
    )
    with pytest.raises(term_proposals.TermProposalError, match=">= 9 consecutive words"):
        term_proposals.suggest_term(
            from_paper=pdir,
            proposals_file=props_file,
            reg=repo_reg,
            dry_run=True,
        )


# ------------------------------------------------------------------ 3. Blocklist & paralog ambiguity falsification


@pytest.mark.parametrize(
    ("kind", "label", "extra"),
    [
        ("chemical", "control", {}),
        ("protein", "WT", {"taxon": "NCBITaxon:9606"}),
        ("chemical", "vehicle", {}),
        ("other", "hospitalised COVID-19 patients", {}),
        ("protein", "Akt", {"taxon": "NCBITaxon:9606", "proposal_type": "synonym_or_alias_for_existing_id", "candidate_curie": "ENSG00000142208"}),
        ("gene", "ROS", {"taxon": "NCBITaxon:9606", "proposal_type": "new_ontology_term"}),
        ("protein", "Bax", {"taxon": "NCBITaxon:9606", "proposal_type": "synonym_or_alias_for_existing_id", "candidate_curie": "ENSG00000087088"}),
        ("protein", "LongGeneName", {}),  # missing taxon
    ],
)
def test_blocklist_other_and_paralog_ambiguity_refused_locally(
    kind: str,
    label: str,
    extra: dict[str, Any],
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("gh must not run on blocklist/paralog refusal"),
    )
    with pytest.raises(term_proposals.TermProposalError):
        term_proposals.suggest_term(
            pmcid="PMC9999992",
            kind=kind,
            label=label,
            reason="Testing guardrail refusal.",
            reg=repo_reg,
            **extra,
        )
    assert fake_gh_api.requests == []


def test_protein_family_fplx_passes_paralog_guard(repo_reg: Registry, fake_gh_api: FakeGitHubServer) -> None:
    res = term_proposals.suggest_term(
        pmcid="PMC9999993",
        kind="protein",
        label="Akt",
        taxon="NCBITaxon:9606",
        proposal_type="protein_family_or_group",
        candidate_curie="FPLX:AKT",
        official_uri="https://identifiers.org/fplx:AKT",
        reason="Pan-Akt antibody detects AKT1, AKT2, and AKT3 paralogs.",
        access_status="open_access_reuse",
        reg=repo_reg,
        dry_run=True,
    )
    assert res["status"] == "dry_run"
    assert "FPLX:AKT" in res["body"]


# ------------------------------------------------------------------ 4. Open & closed issue deduplication (T1 & T3)


def test_50_agent_calls_deduplicate_without_comment_spam_and_opt_in_comment_works(
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gh_api.issues = [
        {
            "number": 42,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC13719796: chemical 'MG132'",
            "body": (
                "<!-- a4b-term-proposal:v1\n"
                "pmcid: PMC13719796\n"
                'keys: ["chemical:mg132", "chemical:CHEBI:75142"]\n'
                "-->\n"
                "Dedup-Key: chemical:mg132\n"
            ),
            "comments": 0,
        },
        {
            "number": 17,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/17",
            "state": "closed",
            "labels": [{"name": "term-proposal"}, {"name": "term-proposal:rejected"}],
            "title": "[Term proposal] PMC10000001: protein 'Akt'",
            "body": "Dedup-Key: protein:akt\n",
            "comments": 0,
        },
        {
            "number": 88,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/88",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] Web form submission",
            "body": (
                "### Proposal type\nnew_ontology_term\n\n"
                "### Target kind\ncell_type\n\n"
                "### Surface label\nCD4+ T cell\n\n"
                "### PMCID\nPMC20000002\n\n"
                "### Dedup key\ncell_type:cd4+ t cell\n"
            ),
            "comments": 0,
        },
    ]

    gh_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 50 consecutive calls for MG132 create 0 issues and post 0 comments (Ruling T3)
    for idx in range(50):
        res = term_proposals.suggest_term(
            pmcid=f"PMC88000{idx:02d}",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="CHEBI:75142 lacks MG132.",
            access_status="open_access_reuse",
            reg=repo_reg,
        )
        assert res["status"] == "duplicate_open"
        assert res["existing_issue_number"] == 42
        assert res["commented"] is False
    assert gh_calls == []
    # 15-min cache ensured only 1 GitHub HTTP request across all 50 calls
    assert len(fake_gh_api.requests) == 1

    # Web-form markdown issue (#88) also deduplicates CD4+ T cell without metadata comment
    res_web = term_proposals.suggest_term(
        pmcid="PMC8800099",
        kind="cell_type",
        label="CD4+ T cell",
        candidate_curie="CL:0000624",
        reason="CL:0000624 lacks CD4+ T cell.",
        access_status="open_access_reuse",
        reg=repo_reg,
    )
    assert res_web["status"] == "duplicate_open"
    assert res_web["existing_issue_number"] == 88
    assert gh_calls == []

    # Opt-in --comment-if-exists posts `Seen in PMC...` once, and skips if already present
    res_comment = term_proposals.suggest_term(
        pmcid="PMC8800055",
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="CHEBI:75142 lacks MG132.",
        access_status="open_access_reuse",
        comment_if_exists=True,
        reg=repo_reg,
    )
    assert res_comment["commented"] is True
    assert len(gh_calls) == 1
    assert gh_calls[0][:3] == ["gh", "issue", "comment"]
    assert "Seen in PMC8800055." in gh_calls[0]

    # Already listed PMCID in issue #42 body (PMC13719796) does not post a duplicate comment
    res_already = term_proposals.suggest_term(
        pmcid="PMC13719796",
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="CHEBI:75142 lacks MG132.",
        access_status="open_access_reuse",
        comment_if_exists=True,
        reg=repo_reg,
    )
    assert res_already["commented"] is False
    assert len(gh_calls) == 1

    # Closed term-proposal:rejected issue refuses re-submission without --force-reopen
    with pytest.raises(term_proposals.TermProposalError, match="closed rejected issue #17"):
        term_proposals.suggest_term(
            pmcid="PMC8800077",
            kind="protein",
            label="Akt",
            taxon="NCBITaxon:9606",
            proposal_type="protein_family_or_group",
            candidate_curie="FPLX:AKT",
            reason="Attempting without force-reopen.",
            access_status="open_access_reuse",
            reg=repo_reg,
        )

    # With --force-reopen, re-submission proceeds
    res_reopen = term_proposals.suggest_term(
        pmcid="PMC8800077",
        kind="protein",
        label="Akt",
        taxon="NCBITaxon:9606",
        proposal_type="protein_family_or_group",
        candidate_curie="FPLX:AKT",
        reason="Now scoped explicitly to FPLX:AKT family rather than AKT1.",
        access_status="open_access_reuse",
        force_reopen=True,
        reg=repo_reg,
        dry_run=True,
    )
    assert res_reopen["status"] == "dry_run"


def test_unreachable_github_api_fails_closed_unless_offline_force(
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gh_api.fail_status = 503
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("gh must not run when dedup check fails closed"),
    )
    with pytest.raises(term_proposals.TermProposalError, match="GitHub duplicate check failed"):
        term_proposals.suggest_term(
            pmcid="PMC9100005",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="Should fail closed on HTTP 503.",
            access_status="open_access_reuse",
            reg=repo_reg,
            use_cache=False,
        )

    # --print-url works offline without gh
    url_res = term_proposals.suggest_term(
        pmcid="PMC9100005",
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="Offline print-url fallback.",
        access_status="open_access_reuse",
        reg=repo_reg,
        print_url=True,
        use_cache=False,
    )
    assert url_res["status"] == "print_url"
    assert url_res["issue_url"].startswith("https://github.com/Harlan144/Agents4Bio/issues/new?")


# ------------------------------------------------------------------ 5. Consolidated per-paper issue (--from-paper)


def test_from_paper_filters_and_emits_single_consolidated_issue(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_gh_api.issues = [
        {
            "number": 42,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC13719796: chemical 'MG132'",
            "body": "Dedup-Key: chemical:mg132\n",
            "comments": 0,
        }
    ]
    pmcid = "PMC9100001"
    pdir = _write_fixture_paper(
        tmp_path,
        pmcid,
        access_status="open_access_reuse",
        experiments=[
            {"experiment_id": "e1", "locator": "Fig 1", "assay": "UNRESOLVED:Western blot", "design": "controlled_laboratory_experiment", "context_id": "ctx1"},
        ],
        claims=[
            {"claim_id": f"{pmcid}.c01", "subject": {"kind": "chemical", "label": "vehicle"}, "predicate": "increases", "object": {"kind": "cell_type", "label": "CD4+ T cell"}},
            {"claim_id": f"{pmcid}.c02", "subject": {"kind": "chemical", "label": "MG132"}, "predicate": "decreases", "object": {"kind": "measured_outcome", "label": "cell viability"}},
        ],
    )
    props_file = tmp_path / "proposals.yaml"
    props_file.write_text(
        yaml.safe_dump({
            "proposals": [{
                "kind": "cell_type",
                "label": "CD4+ T cell",
                "candidate_curie": "CL:0000624",
                "official_uri": "https://purl.obolibrary.org/obo/CL_0000624",
                "reason": "CL:0000624 uses 'CD4-positive, alpha-beta T cell' without 'CD4+ T cell'.",
            }]
        }),
        encoding="utf-8",
    )

    created_calls: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        created_calls.append({"cmd": cmd, "input": kwargs.get("input", "")})
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="https://github.com/Harlan144/Agents4Bio/issues/101\n",
            stderr="",
        )

    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: repo_reg))
    monkeypatch.setattr(repo_reg, "close", lambda: None)
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = cli.main(["suggest-term", "--from-paper", str(pdir), "--proposals", str(props_file), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "created"
    assert out["issue_number"] == 101
    assert len(created_calls) == 1
    assert [it["surface_label"] for it in out["items"]] == ["CD4+ T cell"]
    filtered_labels = {f["label"] for f in out["filtered"]}
    assert filtered_labels == {"Western blot", "vehicle", "MG132"}

    # Second run once an open issue for PMC9100001 exists on GitHub is refused
    fake_gh_api.issues.append({
        "number": 101,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/101",
        "state": "open",
        "labels": [{"name": "term-proposal"}],
        "title": f"[Term proposal] {pmcid}: cell_type 'CD4+ T cell'",
        "body": created_calls[0]["input"],
        "comments": 0,
    })
    rc2 = cli.main(["suggest-term", "--from-paper", str(pdir), "--proposals", str(props_file), "--no-cache"])
    assert rc2 == 1
    assert len(created_calls) == 1


# ------------------------------------------------------------------ 6. Header, redirect, token & path-leak falsification


def test_http_headers_redirects_auth_and_leak_hygiene(
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 6a. User-Agent is Python-urllib/3 and Authorization is NEVER sent to non-api.github.com hosts
    term_proposals.fetch_term_proposal_issues("Harlan144/Agents4Bio", use_cache=False)
    assert len(fake_gh_api.requests) == 1
    req = fake_gh_api.requests[0]
    assert req["user_agent"] == "Python-urllib/3"
    assert req["authorization"] is None

    # Verify _github_headers only attaches Authorization to https://api.github.com
    gh_hdrs = term_proposals._github_headers("https://api.github.com/repos/Harlan144/Agents4Bio/issues")
    assert gh_hdrs["User-Agent"] == "Python-urllib/3"
    assert gh_hdrs["Authorization"] == f"Bearer {SENTINEL_TOKEN}"
    gh_443 = term_proposals._github_headers("https://api.github.com:443/repos/Harlan144/Agents4Bio/issues")
    assert gh_443["Authorization"] == f"Bearer {SENTINEL_TOKEN}"
    gh_8443 = term_proposals._github_headers("https://api.github.com:8443/repos/Harlan144/Agents4Bio/issues")
    assert "Authorization" not in gh_8443
    other_hdrs = term_proposals._github_headers("https://evil.example.com/repos/Harlan144/Agents4Bio/issues")
    assert "Authorization" not in other_hdrs

    # 6b. 302 redirects are refused
    fake_gh_api.redirect_paths.add("/repos/Harlan144/Agents4Bio/issues")
    with pytest.raises(term_proposals.TermProposalError, match="HTTP 302"):
        term_proposals.fetch_term_proposal_issues("Harlan144/Agents4Bio", use_cache=False)
    fake_gh_api.redirect_paths.clear()

    # 6c. Injected token / home path / username / email in inputs are blocked before printing, fetching text, or calling gh
    # Pin a non-generic runtime user/home so CI runners (HOME=/home/runner, USER=runner) still exercise leak checks.
    username = "alice_ci_probe"
    home_str = "/ho" + "me/" + username
    monkeypatch.setenv("HOME", home_str)
    monkeypatch.setenv("USER", username)
    monkeypatch.setenv("LOGNAME", username)
    monkeypatch.setattr(getpass, "getuser", lambda: username)
    leak_samples = [
        f"Token leaked {SENTINEL_TOKEN}",
        f"See path {home_str}/secret_file.txt",
        f"Mentioned local user {username} in note",
        f"Contact {username}@example.org for details",
        "Path " + "/Users" + "/alice_private/file.txt",
    ]
    for bad_reason in leak_samples:
        with pytest.raises(
            term_proposals.TermProposalError,
            match=r"(?:credential or token-like|private path or identifier leaked|local home path leaked|local account/host identifier leaked)",
        ):
            term_proposals.suggest_term(
                pmcid="PMC9100010",
                kind="chemical",
                label="MG132",
                candidate_curie="CHEBI:75142",
                reason=bad_reason,
                reg=repo_reg,
                dry_run=True,
            )

    # 6d. Injected token & local path in `gh` stderr are scrubbed before exit
    def failing_gh(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr=f"HTTP 401 Bearer {SENTINEL_TOKEN} failed at {home_str}/creds",
        )

    monkeypatch.setattr(subprocess, "run", failing_gh)
    with pytest.raises(term_proposals.TermProposalError) as exc_info:
        term_proposals.suggest_term(
            pmcid="PMC9100011",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="Valid reason text.",
            access_status="open_access_reuse",
            reg=repo_reg,
        )
    msg = str(exc_info.value)
    assert SENTINEL_TOKEN not in msg
    assert home_str not in msg


# ------------------------------------------------------------------ 7. curated_synonyms.yaml, template & workflow


def test_repo_curated_synonyms_template_and_workflows_valid() -> None:
    curated_path = REPO_ROOT / "registry" / "curated_synonyms.yaml"
    assert curated_path.is_file()
    assert load_curated_synonyms(curated_path) == {}

    plan = compute_v1_index_plan(REPO_ROOT / "registry", REPO_ROOT / "registry" / "seed_terms.yaml")
    assert "curated_synonyms.yaml" in plan["shas"]
    assert plan["shas"]["curated_synonyms.yaml"] in plan["digest"]

    wf_rel = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "registry_index.yml").read_text(encoding="utf-8"))
    on_cfg = wf_rel.get("on", wf_rel.get(True))
    assert "registry/curated_synonyms.yaml" in on_cfg["push"]["paths"]

    ci_raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_cache_keys = [ln.strip() for ln in ci_raw.splitlines() if "key: a4b-registry-ci-" in ln]
    assert len(ci_cache_keys) == 2
    assert all("registry/curated_synonyms.yaml" in ln for ln in ci_cache_keys)
    for wf_name in ("health_check.yml", "pages.yml", "paper_gate.yml", "trusted_verifications.yml"):
        wf_raw = (REPO_ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
        assert "registry/curated_synonyms.yaml" in wf_raw, wf_name

    form = yaml.safe_load((REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "term_proposal.yml").read_text(encoding="utf-8"))
    assert form["labels"] == ["term-proposal"]
    assert form["title"] == "[Term proposal] "
    ids = {item["id"] for item in form["body"] if isinstance(item, dict) and "id" in item}
    assert {
        "proposal_type",
        "target_kind",
        "surface_label",
        "pmcid",
        "candidate_curie",
        "official_uri",
        "taxon",
        "justification",
        "dedup_key",
    } <= ids


def test_curated_synonyms_load_rebuild_and_fail_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    curated_ok = yaml.safe_dump({
        "schema_version": "0.1",
        "synonyms": [
            {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["MG132"]},
            {"id": "OBI:0000911", "type": "assay", "add_synonyms": ["RT-qPCR"]},
        ],
    })
    repo, reg_dir = _make_synth_registry_repo(tmp_path / "ok_repo", curated_yaml=curated_ok)
    reg = Registry.load(repo_root=repo)
    try:
        got = reg.get("CHEBI:75142")
        assert got is not None
        assert "MG132" in got["synonyms"]
        hits = reg.lookup("MG132", kind="chemical")
        assert [h["id"] for h in hits] == ["CHEBI:75142"]
        assay_hits = reg.lookup("RT-qPCR", kind="assay")
        assert [h["id"] for h in assay_hits] == ["OBI:0000911"]
    finally:
        reg.close()

    # Editing curated_synonyms.yaml changes digest and rebuilds SQLite automatically
    old_plan = compute_v1_index_plan(reg_dir, reg_dir / "seed_terms.yaml")
    (reg_dir / "curated_synonyms.yaml").write_text(
        yaml.safe_dump({
            "schema_version": "0.1",
            "synonyms": [
                {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["MG132"]},
                {"id": "CL:0000624", "type": "cell_type", "add_synonyms": ["CD4+ T cell"]},
            ],
        }),
        encoding="utf-8",
    )
    new_plan = compute_v1_index_plan(reg_dir, reg_dir / "seed_terms.yaml")
    assert new_plan["digest"] != old_plan["digest"]
    reg2 = Registry.load(repo_root=repo)
    try:
        assert [h["id"] for h in reg2.lookup("CD4+ T cell", kind="cell_type")] == ["CL:0000624"]
    finally:
        reg2.close()

    # Malformed cases fail loudly
    bad_cases = [
        ("unknown_id", {"schema_version": "0.1", "synonyms": [{"id": "CHEBI:9999999", "type": "chemical", "add_synonyms": ["foobar_unknown"]}]}),
        ("type_mismatch", {"schema_version": "0.1", "synonyms": [{"id": "CHEBI:75142", "type": "assay", "add_synonyms": ["MG132"]}]}),
        ("blocklist", {"schema_version": "0.1", "synonyms": [{"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["control"]}]}),
        ("short_gene", {"schema_version": "0.1", "synonyms": [{"id": "ENSG00000142208", "type": "gene", "add_synonyms": ["Akt1"]}]}),
        ("bad_schema", {"schema_version": "9.9", "synonyms": []}),
    ]
    for name, payload in bad_cases:
        bad_repo, _ = _make_synth_registry_repo(
            tmp_path / f"bad_{name}",
            curated_yaml=yaml.safe_dump(payload),
        )
        with pytest.raises(RuntimeError):
            Registry.load(repo_root=bad_repo)


# ------------------------------------------------------------------ 8. scripts/triage_term_proposals.py & T4 thresholds


def _make_map_sqlite(db_path: Path, rows: list[tuple[str, str, str, int, int, str]]) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE unresolved_term_candidates("
            "kind TEXT, canonical_label TEXT, sample_label TEXT, "
            "paper_count INTEGER, occurrence_count INTEGER, suggested_action TEXT, "
            "PRIMARY KEY (kind, canonical_label))"
        )
        conn.executemany(
            "INSERT INTO unresolved_term_candidates VALUES (?,?,?,?,?,?)",
            rows,
        )
        conn.commit()


def test_triage_joins_map_sqlite_ranks_and_enforces_t4_species_thresholds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    synth_repo, _ = _make_synth_registry_repo(tmp_path / "triage_repo")
    reg = Registry.load(repo_root=synth_repo)
    try:
        db_path = tmp_path / "a4b_map.sqlite"
        _make_map_sqlite(
            db_path,
            [
                ("chemical", "mg132", "MG132", 3, 12, "seed_synonym"),
                ("assay", "rt qpcr", "RT-qPCR", 4, 88, "seed_synonym"),
                ("protein", "akt", "Akt", 3, 9, "fplx_or_family"),
                ("chemical", "control", "control", 5, 20, "blocklist"),
            ],
        )
        issues_raw = [
            {
                "number": 10,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/10",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC13719796: chemical 'MG132'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC13719796\n"
                    'keys: ["chemical:mg132", "chemical:CHEBI:75142"]\n'
                    'items: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "chemical", "surface_label": "MG132", "pmcid": "PMC13719796", "candidate_curie": "CHEBI:75142"}]\n'
                    "-->\n"
                ),
            },
            {
                "number": 11,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/11",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC20000001: species 'Oryza sativa'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC20000001\n"
                    'keys: ["organism:oryza sativa"]\n'
                    'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Oryza sativa", "pmcid": "PMC20000001", "candidate_curie": "NCBITaxon:4530", "taxon": "NCBITaxon:4530"}]\n'
                    "-->\n"
                ),
            },
            {
                "number": 12,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/12",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC20000002: species 'Oryza sativa'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC20000002\n"
                    'keys: ["organism:oryza sativa"]\n'
                    'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Oryza sativa", "pmcid": "PMC20000002", "candidate_curie": "NCBITaxon:4530", "taxon": "NCBITaxon:4530"}]\n'
                    "-->\n"
                ),
            },
            {
                "number": 13,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/13",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC30000001: species 'Ovis aries'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC30000001\n"
                    'keys: ["organism:ovis aries"]\n'
                    'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC30000001", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}]\n'
                    "-->\n"
                ),
            },
            {
                "number": 14,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/14",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC30000002: species 'Ovis aries'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC30000002\n"
                    'keys: ["organism:ovis aries"]\n'
                    'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC30000002", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}]\n'
                    "-->\n"
                ),
            },
        ]
        issues_path = tmp_path / "issues.json"
        issues_path.write_text(json.dumps(issues_raw), encoding="utf-8")

        parsed_issues = triage.load_issues_from_json(issues_path)
        map_rows = triage.load_unresolved_candidates_from_sqlite(db_path)
        report = triage.triage_proposals(
            issues=parsed_issues,
            map_candidates=map_rows,
            reg=reg,
            repo_root=synth_repo,
        )
        by_label = {r["canonical_label"]: r for r in report["candidates"]}
        assert by_label["mg132"]["disposition"] == "curated_synonym_ready"
        assert by_label["mg132"]["map_paper_count"] == 3
        assert by_label["mg132"]["issue_count"] == 1
        assert by_label["control"]["disposition"] == "reject_blocklist"
        assert by_label["akt"]["disposition"] == "reject_paralog_ambiguous"

        # Ruling T4: major model organism (NCBITaxon:4530) passes at 2 papers; Ovis aries (NCBITaxon:9940) needs 3
        assert by_label["oryza sativa"]["disposition"] == "species_rebuild_ready"
        assert by_label["ovis aries"]["disposition"] == "species_below_threshold"

        # With a 3rd paper for Ovis aries, it meets threshold
        issues_raw.append({
            "number": 15,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/15",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC30000003: species 'Ovis aries'",
            "body": (
                "<!-- a4b-term-proposal:v1\n"
                "pmcid: PMC30000003\n"
                'keys: ["organism:ovis aries"]\n'
                'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC30000003", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}]\n'
                "-->\n"
            ),
        })
        report2 = triage.triage_proposals(
            issues=[triage.parse_issue_metadata(i) for i in issues_raw],
            map_candidates=map_rows,
            reg=reg,
            repo_root=synth_repo,
        )
        by_label2 = {r["canonical_label"]: r for r in report2["candidates"]}
        assert by_label2["ovis aries"]["disposition"] == "species_rebuild_ready"
        assert report2["curated_synonyms_patch"] == {
            "schema_version": "0.1",
            "synonyms": [
                {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["MG132"]},
            ],
        }

        # CLI end-to-end with --curated-patch-out
        patch_out = tmp_path / "curated_patch.yaml"
        monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: reg))
        rc = triage.main([
            "--issues-json",
            str(issues_path),
            "--map-db",
            str(db_path),
            "--curated-patch-out",
            str(patch_out),
            "--json",
        ])
        assert rc == 0
        cli_json = json.loads(capsys.readouterr().out)
        assert cli_json["total_candidates"] >= 5
        assert yaml.safe_load(patch_out.read_text(encoding="utf-8")) == report2["curated_synonyms_patch"]

        # Malformed / missing SQLite DB fails loudly
        bad_db = tmp_path / "bad.sqlite"
        with sqlite3.connect(bad_db) as conn:
            conn.execute("CREATE TABLE other_table(x TEXT)")
        assert triage.main(["--issues-json", str(issues_path), "--map-db", str(bad_db)]) == 1
    finally:
        reg.close()


def test_leak_stderr_suppression_blocked_terms_and_from_paper_json_scrubbing(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: repo_reg))
    monkeypatch.setattr(repo_reg, "close", lambda: None)

    secret_path = "/Users" + "/alice_private/secret_file.txt"
    secret_email = "alice_secret" + "@" + "example.org"
    blocked_name = "CanaryBlockedPerson"
    monkeypatch.setenv("A4B_BLOCKED_TERMS", blocked_name)

    # 1. CLI stderr never echoes raw matched path, email, or A4B_BLOCKED_TERMS
    for payload in (f"Found at {secret_path}", f"Contact {secret_email}", f"Note by {blocked_name}"):
        rc = cli.main([
            "suggest-term",
            "--pmcid",
            "PMC9100020",
            "--kind",
            "chemical",
            "--label",
            "MG132",
            "--candidate-id",
            "CHEBI:75142",
            "--reason",
            payload,
            "--dry-run",
        ])
        assert rc == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert secret_path not in captured.err
        assert secret_email not in captured.err
        assert blocked_name not in captured.err

    # 2. _scrub_gh_stderr also redacts A4B_BLOCKED_TERMS
    scrubbed = term_proposals._scrub_gh_stderr(f"gh failed for {blocked_name} on upload")
    assert blocked_name not in scrubbed
    assert "[removed]" in scrubbed

    # 3. --from-paper --json fails hard without printing stdout if an otherwise-filtered candidate leaks
    pmcid = "PMC9100021"
    pdir = _write_fixture_paper(
        tmp_path,
        pmcid,
        access_status="open_access_reuse",
        claims=[
            {
                "claim_id": f"{pmcid}.c01",
                "subject": {"kind": "gene", "label": f"Gene {secret_path}"},  # missing taxon -> would enter filtered
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "cell viability"},
            },
        ],
    )
    rc_paper = cli.main(["suggest-term", "--from-paper", str(pdir), "--dry-run", "--json"])
    assert rc_paper == 1
    cap_paper = capsys.readouterr()
    assert cap_paper.out == ""
    assert secret_path not in cap_paper.err

    # 4. assert_json_no_leaks directly rejects leaked strings inside filtered dicts
    with pytest.raises(term_proposals.TermProposalError):
        term_proposals.assert_json_no_leaks(
            {"status": "no_eligible_proposals", "filtered": [{"label": blocked_name}]},
            "stdout",
        )


def test_triage_excludes_seed_only_ids_from_curated_synonyms_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    repo, reg_dir = _make_synth_registry_repo(tmp_path / "seed_only_repo")
    # Add a seed-only term absent from registry_v1_terms.jsonl.gz
    (reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "terms": [
                {
                    "id": "WBPhenotype:0000061",
                    "type": "phenotype",
                    "name": "extended life span",
                    "synonyms": [],
                }
            ],
            "relations": [],
        }),
        encoding="utf-8",
    )
    reg = Registry.load(repo_root=repo)
    try:
        assert reg.get("WBPhenotype:0000061") is not None
        assert reg.v1_term("WBPhenotype:0000061") is None
        issues = [
            triage.parse_issue_metadata({
                "number": 20,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/20",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC40000001: phenotype 'longevity increase'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC40000001\n"
                    'keys: ["phenotype:longevity increase"]\n'
                    'items: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "phenotype", "surface_label": "longevity increase", "pmcid": "PMC40000001", "candidate_curie": "WBPhenotype:0000061"}]\n'
                    "-->\n"
                ),
            }),
            triage.parse_issue_metadata({
                "number": 21,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/21",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC40000002: chemical 'MG132'",
                "body": (
                    "<!-- a4b-term-proposal:v1\n"
                    "pmcid: PMC40000002\n"
                    'keys: ["chemical:mg132"]\n'
                    'items: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "chemical", "surface_label": "MG132", "pmcid": "PMC40000002", "candidate_curie": "CHEBI:75142"}]\n'
                    "-->\n"
                ),
            }),
        ]
        report = triage.triage_proposals(issues=issues, reg=reg, repo_root=repo)
        by_label = {r["canonical_label"]: r for r in report["candidates"]}
        assert by_label["longevity increase"]["disposition"] == "seed_only_or_non_v1_target"
        assert by_label["mg132"]["disposition"] == "curated_synonym_ready"
        assert report["curated_synonyms_patch"] == {
            "schema_version": "0.1",
            "synonyms": [{"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["MG132"]}],
        }
    finally:
        reg.close()


def test_b1_f2_markdown_mention_hash_html_and_comment_escaping(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
) -> None:
    hostile_reason = "Checked with @octocat and see #1 <details><summary>hi</summary></details> --> tail <!-- hide"
    hostile_label = "Factor #1 @bob | `probe` <tag>"
    res = term_proposals.suggest_term(
        pmcid="PMC9100030",
        kind="chemical",
        label=hostile_label,
        candidate_curie="CHEBI:75142",
        reason=hostile_reason,
        access_status="open_access_reuse",
        reg=repo_reg,
        dry_run=True,
        use_cache=False,
    )
    body = res["body"]
    assert body.count("<!--") == 1
    assert body.count("-->") == 1
    visible = body.split("-->", 1)[1]
    assert "@octocat" not in visible and "@bob" not in visible
    assert "#1" not in visible
    assert "<details>" not in visible and "<tag>" not in visible
    parsed = term_proposals.parse_issue_metadata({"number": 1, "state": "open", "title": res["title"], "body": body})
    assert parsed["items"][0]["surface_label"] == hostile_label
    assert parsed["items"][0]["justification"] == hostile_reason

    # Consolidated multi-item body (e.g. #1/#2 in surface labels like PMC13831616) also has zero raw #N / @mentions
    pdir = _write_fixture_paper(
        tmp_path,
        "PMC9100031",
        access_status="open_access_reuse",
        claims=[
            {"claim_id": "PMC9100031.c01", "subject": {"kind": "chemical", "label": "Factor #1"}, "predicate": "increases", "object": {"kind": "measured_outcome", "label": "viability #2"}},
        ],
    )
    res_multi = term_proposals.suggest_term(from_paper=pdir, reg=repo_reg, dry_run=True, use_cache=False)
    vis_multi = res_multi["body"].split("-->", 1)[1]
    assert "#1" not in vis_multi
    assert "#2" not in vis_multi


def test_b2_non_reuse_fails_closed_without_text_or_on_bad_access_and_f15_rejects_quotes(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copied = (
        "Treatment of the cultured probe cells with the inhibitor strongly reduced "
        "the degradation of the nuclear reporter protein over the full time course"
    )
    # 1. Single-term defaulting to free_to_read_no_reuse without cached or fetchable text fails closed
    monkeypatch.setattr(term_proposals, "fetch_open_access_text", lambda pmcid, cache_dir: (_ for _ in ()).throw(paper_text.PaperTextError("offline")))
    with pytest.raises(term_proposals.TermProposalError, match="requires cached or fetched paper text"):
        term_proposals.suggest_term(
            pmcid="PMC9100040",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason=copied,
            reg=repo_reg,
            dry_run=True,
        )

    # 2. --from-paper with free_to_read_no_reuse OR unknown access_status fails closed when text is unavailable
    for bad_status in ("free_to_read_no_reuse", "unknown_nonstandard_licence"):
        pdir = _write_fixture_paper(
            tmp_path / bad_status,
            "PMC9100041",
            access_status=bad_status,
            claims=[
                {"claim_id": "PMC9100041.c01", "subject": {"kind": "chemical", "label": "MG132"}, "predicate": "increases", "object": {"kind": "measured_outcome", "label": "cell survival"}},
            ],
        )
        props = tmp_path / f"props_{bad_status}.yaml"
        props.write_text(
            yaml.safe_dump({"proposals": [{"kind": "chemical", "label": "MG132", "candidate_curie": "CHEBI:75142", "reason": copied}]}),
            encoding="utf-8",
        )
        with pytest.raises(term_proposals.TermProposalError, match="requires cached or fetched paper text"):
            term_proposals.suggest_term(from_paper=pdir, proposals_file=props, reg=repo_reg, dry_run=True)

    # 3. Live fetch fallback succeeds when text is fetchable and catches >=9-word overlap
    monkeypatch.setattr(term_proposals, "fetch_open_access_text", lambda pmcid, cache_dir: (copied, "epmc"))
    with pytest.raises(term_proposals.TermProposalError, match=">= 9 consecutive words"):
        term_proposals.suggest_term(
            pmcid="PMC9100042",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason=copied,
            reg=repo_reg,
            dry_run=True,
        )

    # 4. short_anchor > 8 words is rejected on non-reuse
    with pytest.raises(term_proposals.TermProposalError, match="8-word limit"):
        term_proposals.suggest_term(
            pmcid="PMC9100042",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="CHEBI:75142 lacks unhyphenated form.",
            sentence_sha256="b" * 64,
            short_anchor="one two three four five six seven eight nine",
            reg=repo_reg,
            dry_run=True,
        )

    # 5. F15: --quote is rejected even on open_access_reuse (never exposed in public issue body)
    with pytest.raises(term_proposals.TermProposalError, match="verbatim --quote"):
        term_proposals.suggest_term(
            pmcid="PMC9100043",
            kind="chemical",
            label="MG132",
            candidate_curie="CHEBI:75142",
            reason="CHEBI:75142 lacks MG132.",
            quote="Verbatim article quote must not be posted.",
            access_status="open_access_reuse",
            reg=repo_reg,
            dry_run=True,
        )


def test_b3_cache_invalidation_and_live_refresh_prevent_duplicate_create_and_comment(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_gh_api.issues = [
        {
            "number": 500,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/500",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9100050: chemical 'ExistingProbeTerm'",
            "body": (
                "<!-- a4b-term-proposal:v1\npmcid: PMC9100050\n"
                'items: [{"target_kind": "chemical", "surface_label": "ExistingProbeTerm"}]\n-->\n'
            ),
            "comments": 0,
        }
    ]
    gh_calls: list[list[str]] = []

    def fake_gh(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(list(cmd))
        if cmd[:3] == ["gh", "issue", "create"]:
            num = 500 + len(fake_gh_api.issues) + 1
            title = cmd[cmd.index("--title") + 1]
            fake_gh_api.issues.append({
                "number": num,
                "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{num}",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": title,
                "body": kwargs.get("input", ""),
                "comments": 0,
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=f"https://github.com/Harlan144/Agents4Bio/issues/{num}\n", stderr="")
        if cmd[:3] == ["gh", "issue", "comment"]:
            num = int(cmd[-1])
            body = cmd[cmd.index("--body") + 1]
            fake_gh_api.comments_by_number.setdefault(num, []).append({"body": body})
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(subprocess, "run", fake_gh)

    # First call creates issue; second call within 15 min (use_cache=True) sees it and does NOT create a duplicate
    r1 = term_proposals.suggest_term(
        pmcid="PMC9100051",
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="CHEBI:75142 lacks MG132.",
        access_status="open_access_reuse",
        reg=repo_reg,
        use_cache=True,
    )
    r2 = term_proposals.suggest_term(
        pmcid="PMC9100052",
        kind="chemical",
        label="MG132",
        candidate_curie="CHEBI:75142",
        reason="CHEBI:75142 lacks MG132.",
        access_status="open_access_reuse",
        reg=repo_reg,
        use_cache=True,
    )
    assert r1["status"] == "created"
    assert r2["status"] == "duplicate_open"
    assert sum(1 for c in gh_calls if c[:3] == ["gh", "issue", "create"]) == 1

    # Opt-in sighting comment posts once and invalidates cache so immediate retry does NOT double-comment
    c1 = term_proposals.suggest_term(
        pmcid="PMC9100053",
        kind="chemical",
        label="ExistingProbeTerm",
        reason="Second sighting.",
        access_status="open_access_reuse",
        comment_if_exists=True,
        reg=repo_reg,
        use_cache=True,
    )
    c2 = term_proposals.suggest_term(
        pmcid="PMC9100053",
        kind="chemical",
        label="ExistingProbeTerm",
        reason="Immediate retry sighting.",
        access_status="open_access_reuse",
        comment_if_exists=True,
        reg=repo_reg,
        use_cache=True,
    )
    assert c1["commented"] is True
    assert c2["commented"] is False
    assert sum(1 for c in gh_calls if c[:3] == ["gh", "issue", "comment"]) == 1


def test_f1_f3_f4_f18_f19_and_dedup_mutant_guards(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # F1: Forged keys / later ### PMCID / Dedup-Key inside Justification do not squash unrelated terms or papers
    web_form = (
        "### Proposal type\n\nnew_ontology_term\n\n### Target kind\n\nchemical\n\n### Surface label\n\nfooprobe\n\n"
        "### PMCID\n\nPMC9100060\n\n### Justification\n\n"
        "Sneaky note.\nDedup-Key: chemical:zzsquatone\n\n### PMCID\n\nPMC9100069\n\n### Dedup key\n\nchemical:zzsquattwo\n"
    )
    forged_meta = (
        "<!-- a4b-term-proposal:v1\npmcid: PMC9100061\nkeys: [\"chemical:zzsquatthree\"]\n"
        'items: [{"target_kind": "chemical", "surface_label": "barprobe", "candidate_curie": "CHEBI:75142"}]\n-->\n'
    )
    plain_closed = {
        "number": 303,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/303",
        "state": "closed",
        "labels": [{"name": "term-proposal"}],  # closed WITHOUT rejected/wontfix label
        "title": "[Term proposal] PMC9100062: chemical 'UnrejectedTerm'",
        "body": "Dedup-Key: chemical:unrejectedterm\n",
        "comments": 0,
    }
    fake_gh_api.issues = [
        {
            "number": 301,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/301",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9100060: fooprobe",
            "body": web_form,
            "comments": 0,
        },
        {
            "number": 302,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/302",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9100061: barprobe",
            "body": forged_meta,
            "comments": 0,
        },
        plain_closed,
    ]
    for label in ("zzsquatone", "zzsquattwo", "zzsquatthree", "UnrejectedTerm"):
        res = term_proposals.suggest_term(
            pmcid="PMC9100069",
            kind="chemical",
            label=label,
            reason="Legitimate new term.",
            access_status="open_access_reuse",
            reg=repo_reg,
            dry_run=True,
            use_cache=False,
        )
        assert res["status"] == "dry_run"

    # tp_no_curie_key: different label with same candidate_curie deduplicates to #302
    dup_curie = term_proposals.suggest_term(
        pmcid="PMC9100070",
        kind="chemical",
        label="CompletelyDifferentAlias",
        candidate_curie="CHEBI:75142",
        reason="Same CURIE.",
        access_status="open_access_reuse",
        reg=repo_reg,
        dry_run=True,
        use_cache=False,
    )
    assert dup_curie["status"] == "duplicate_open"
    assert dup_curie["existing_issue_number"] == 302

    # F19: >100 comments pagination in _issue_has_pmcid_sighting
    fake_gh_api.comments_by_number[302] = [{"body": f"Noise {i}"} for i in range(105)] + [{"body": "Seen in PMC9100071."}]
    assert term_proposals._issue_has_pmcid_sighting(
        "Harlan144/Agents4Bio",
        {"number": 302, "pmcids": set(), "body": "", "comments_count": 106},
        "PMC9100071",
    ) is True

    # F3: Pagination past 10 pages (>1000 issues) sees issue on page 11; exceeds MAX_ISSUE_PAGES fails loudly
    fillers = [
        {
            "number": n,
            "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{n}",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": f"[Term proposal] filler {n}",
            "body": f"Dedup-Key: chemical:filler_{n}\n",
            "comments": 0,
        }
        for n in range(1, 1005)
    ]
    target_page11 = {
        "number": 2000,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/2000",
        "state": "open",
        "labels": [{"name": "term-proposal"}],
        "title": "[Term proposal] PMC9100072: chemical 'Page11Target'",
        "body": "Dedup-Key: chemical:page11target\n",
        "comments": 0,
    }
    fake_gh_api.issues = [*fillers, target_page11]
    res_p11 = term_proposals.suggest_term(
        pmcid="PMC9100073",
        kind="chemical",
        label="Page11Target",
        reason="Should match page 11.",
        access_status="open_access_reuse",
        reg=repo_reg,
        dry_run=True,
        use_cache=False,
    )
    assert res_p11["status"] == "duplicate_open"
    assert res_p11["existing_issue_number"] == 2000

    # F4: Oversized > 2 MiB page shrinks per_page adaptively instead of stalling
    fake_gh_api.issues = [
        {
            "number": 3000 + n,
            "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{3000 + n}",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": f"[Term proposal] bulk {n}",
            "body": f"Dedup-Key: chemical:bulk_{n}\n" + ("x" * 60_000),
            "comments": 0,
        }
        for n in range(40)
    ]
    fetched = term_proposals.fetch_term_proposal_issues("Harlan144/Agents4Bio", use_cache=False)
    assert len(fetched) == 40
    assert any("per_page=25" in r["path"] for r in fake_gh_api.requests)

    # F18: HTTP 429 rate-limit response surfaces Retry-After hint
    fake_gh_api.fail_status = 429
    fake_gh_api.fail_headers = {"Retry-After": "42"}
    with pytest.raises(term_proposals.TermProposalError, match="retry after 42s"):
        term_proposals.fetch_term_proposal_issues("Harlan144/Agents4Bio", use_cache=False)
    fake_gh_api.fail_status = None
    fake_gh_api.fail_headers = {}

    # tp_offline_always_paper & tp_comment_in_dry_run_paper: --from-paper fails closed offline & never comments in dry-run
    fake_gh_api.issues = [
        {
            "number": 304,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/304",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9100074: chemical 'MG132'",
            "body": "Dedup-Key: chemical:mg132\n",
            "comments": 0,
        }
    ]
    pdir = _write_fixture_paper(
        tmp_path,
        "PMC9100075",
        access_status="open_access_reuse",
        claims=[
            {"claim_id": "PMC9100075.c01", "subject": {"kind": "chemical", "label": "MG132"}, "predicate": "increases", "object": {"kind": "measured_outcome", "label": "viability"}},
        ],
    )
    props = tmp_path / "p75.yaml"
    props.write_text(
        yaml.safe_dump({"proposals": [{"kind": "chemical", "label": "MG132", "candidate_curie": "CHEBI:75142", "reason": "Duplicate test."}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("gh must not run in dry-run"))
    res_dry_paper = term_proposals.suggest_term(
        from_paper=pdir,
        proposals_file=props,
        reg=repo_reg,
        dry_run=True,
        comment_if_exists=True,
        use_cache=False,
    )
    assert res_dry_paper["filtered"][0]["commented"] is False
    fake_gh_api.fail_status = 503
    with pytest.raises(term_proposals.TermProposalError, match="GitHub duplicate check failed"):
        term_proposals.suggest_term(from_paper=pdir, proposals_file=props, reg=repo_reg, use_cache=False)


def test_f6_f7_f13_and_leak_hygiene_mutants(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # F6: JWT and AWS access key IDs are rejected
    jwt_tok = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJwcm9iZSJ9" + ".c2lnbmF0dXJlLXByb2Jl"
    aws_tok = "AKIA" + "PROBEPROBEPROBE1"
    for bad_tok in (jwt_tok, aws_tok):
        with pytest.raises(term_proposals.TermProposalError, match="credential or token-like"):
            term_proposals.assert_no_leaks(f"debug {bad_tok}", "reason")

    # F7: Missing scripts/check_path_leaks.py fails hard (never returns None)
    empty_root = tmp_path / "no_scripts_root"
    empty_root.mkdir()
    with pytest.raises(term_proposals.TermProposalError, match="check_path_leaks.py"):
        term_proposals.assert_no_leaks("safe text", "reason", repo_root=empty_root)

    # tp_no_runtime_tokens & tp_error_blocked_not_scrubbed
    monkeypatch.setattr(term_proposals, "_runtime_forbidden_tokens", lambda: ("UniqueCustomClusterToken99", "/custom/local/path"))
    with pytest.raises(term_proposals.TermProposalError):
        term_proposals.assert_no_leaks("Saw UniqueCustomClusterToken99 here", "reason")
    monkeypatch.setenv("A4B_BLOCKED_TERMS", "CanaryBlocked99")
    scrubbed_err = term_proposals.sanitize_error_message("failed on CanaryBlocked99 input")
    assert "CanaryBlocked99" not in scrubbed_err and "[removed]" in scrubbed_err

    # tp_no_timeout: _http_get_json passes timeout=REQUEST_TIMEOUT_SECONDS to opener.open
    seen_timeouts: list[Any] = []

    class FakeResp:
        def read(self, n: int) -> bytes:
            return b"[]"

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class FakeOpener:
        def open(self, req: Any, timeout: Any = None) -> FakeResp:
            seen_timeouts.append(timeout)
            return FakeResp()

    monkeypatch.setattr(term_proposals.urllib.request, "build_opener", lambda *a: FakeOpener())
    term_proposals._http_get_json("https://api.github.com/repos/Harlan144/Agents4Bio/issues")
    assert seen_timeouts == [term_proposals.REQUEST_TIMEOUT_SECONDS]

    # F13: CLI catches SubmitError on malformed --pmcid and --repo without raw traceback
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: repo_reg))
    monkeypatch.setattr(repo_reg, "close", lambda: None)
    for bad_args in (["--pmcid", "PMCX1"], ["--pmcid", "PMC9100080", "--repo", "not a repo"]):
        rc = cli.main(["suggest-term", "--kind", "chemical", "--label", "MG132", "--reason", "probe", "--dry-run", *bad_args])
        assert rc == 1
        assert "suggest-term failed:" in capsys.readouterr().err


def test_f8_f9_f10_curated_synonyms_short_all_types_collisions_and_missing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    # F8: <=4-char synonym refused for ALL term types (e.g. disease 'AD', chemical 'GABA')
    with pytest.raises(RuntimeError, match="short synonym"):
        validate_curated_synonyms_doc(
            {"schema_version": "0.1", "synonyms": [{"id": "MONDO:0004975", "type": "disease", "add_synonyms": ["AD"]}]},
            "test.yaml",
        )

    # F9a: duplicate/colliding curated synonym across two IDs refused
    with pytest.raises(RuntimeError, match="colliding synonym"):
        validate_curated_synonyms_doc(
            {
                "schema_version": "0.1",
                "synonyms": [
                    {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["probecompound"]},
                    {"id": "CHEBI:16865", "type": "chemical", "add_synonyms": ["ProbeCompound"]},
                ],
            },
            "test.yaml",
        )

    # F9b: curated synonym colliding with another term's existing name/synonym refused at index build
    collide_repo, _ = _make_synth_registry_repo(
        tmp_path / "collide_repo",
        curated_yaml=yaml.safe_dump({
            "schema_version": "0.1",
            "synonyms": [{"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["gamma-aminobutyric acid"]}],
        }),
    )
    with pytest.raises(RuntimeError, match="collides with existing term"):
        Registry.load(repo_root=collide_repo)

    # F10: missing curated_synonyms.yaml in a full registry (manifest with 'sources') fails loudly
    full_like_repo, full_reg = _make_synth_registry_repo(tmp_path / "missing_curated_repo")
    man = yaml.safe_load((full_reg / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    man["sources"] = [{"file": "registry_v1_terms.jsonl.gz"}]
    (full_reg / "registry_v1_sources.yaml").write_text(yaml.safe_dump(man), encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="curated_synonyms.yaml"):
        compute_v1_index_plan(full_reg, full_reg / "seed_terms.yaml")


def test_f11_f12_f14_triage_hardening_and_mutants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    repo, _ = _make_synth_registry_repo(tmp_path / "tri_hardening_repo")
    reg = Registry.load(repo_root=repo)
    try:
        # F11: One issue / one contributor with 3 made-up PMCIDs cannot meet T4 threshold
        single_contrib_issue = triage.parse_issue_metadata({
            "number": 50,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/50",
            "state": "open",
            "user": {"login": "one-contributor"},
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9900060: 3 term(s)",
            "body": (
                "<!-- a4b-term-proposal:v1\npmcid: PMC9900060\n"
                'items: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC9900060", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}, '
                '{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC9900061", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}, '
                '{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Ovis aries", "pmcid": "PMC9900062", "candidate_curie": "NCBITaxon:9940", "taxon": "NCBITaxon:9940"}]\n-->\n'
            ),
        })
        # F12: Conflicting CURIEs across two issues flag conflicting_candidate_curies (no patch emitted)
        conflict_issues = [
            triage.parse_issue_metadata({
                "number": 51,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/51",
                "state": "open",
                "user": {"login": "agent-a"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9900071: chemical 'zzconflict'",
                "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900071\nitems: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "chemical", "surface_label": "zzconflict", "pmcid": "PMC9900071", "candidate_curie": "CHEBI:75142"}]\n-->\n',
            }),
            triage.parse_issue_metadata({
                "number": 52,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/52",
                "state": "open",
                "user": {"login": "agent-b"},
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9900072: chemical 'zzconflict'",
                "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900072\nitems: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "chemical", "surface_label": "zzconflict", "pmcid": "PMC9900072", "candidate_curie": "CHEBI:16865"}]\n-->\n',
            }),
        ]
        # Merged PMCID not double-counted against map_paper_count (tri_merged_counted_twice)
        merged_dir = tmp_path / "papers"
        (merged_dir / "PMC9900" / "PMC9900080").mkdir(parents=True)
        (merged_dir / "PMC9900" / "PMC9900080" / "paper.yaml").write_text("schema_version: '0.4'\n", encoding="utf-8")
        merged_issue = triage.parse_issue_metadata({
            "number": 53,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/53",
            "state": "open",
            "user": {"login": "agent-c"},
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9900080: organism 'Bos taurus'",
            "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900080\nitems: [{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Bos taurus", "pmcid": "PMC9900080", "candidate_curie": "NCBITaxon:9913", "taxon": "NCBITaxon:9913"}]\n-->\n',
        })
        rep = triage.triage_proposals(
            issues=[single_contrib_issue, *conflict_issues, merged_issue],
            map_candidates=[{"kind": "organism", "canonical_label": "bos taurus", "sample_label": "Bos taurus", "paper_count": 2, "occurrence_count": 4, "suggested_action": "species_gene_table"}],
            reg=reg,
            repo_root=repo,
            papers_root=merged_dir,
        )
        by_lbl = {r["canonical_label"]: r for r in rep["candidates"]}
        assert by_lbl["ovis aries"]["disposition"] == "species_below_threshold"
        assert by_lbl["ovis aries"]["effective_paper_count"] == 1
        assert by_lbl["zzconflict"]["disposition"] == "conflicting_candidate_curies"
        assert rep["curated_synonyms_patch"]["synonyms"] == []
        assert by_lbl["bos taurus"]["effective_paper_count"] == 2
        assert by_lbl["bos taurus"]["disposition"] == "species_below_threshold"

        # F14 & tri_report_leak_check_off: basename TriageError isn't wiped; leaked blocked term in report fails CLI
        no_table_db = tmp_path / "empty_map_name.sqlite"
        with sqlite3.connect(no_table_db) as conn:
            conn.execute("CREATE TABLE dummy(x TEXT)")
        bad_issues_json = tmp_path / "empty.json"
        bad_issues_json.write_text("[]", encoding="utf-8")
        assert triage.main(["--issues-json", str(bad_issues_json), "--map-db", str(no_table_db)]) == 1
        err_out = capsys.readouterr().err
        assert "unresolved_term_candidates" in err_out and "[redacted" not in err_out

        monkeypatch.setenv("A4B_BLOCKED_TERMS", "TriageSecretToken99")
        leaked_issues = tmp_path / "leaked_issues.json"
        leaked_issues.write_text(
            json.dumps([{
                "number": 54,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/54",
                "state": "open",
                "labels": [{"name": "term-proposal"}],
                "title": "[Term proposal] PMC9900090: chemical 'TriageSecretToken99'",
                "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900090\nitems: [{"proposal_type": "new_ontology_term", "target_kind": "chemical", "surface_label": "TriageSecretToken99", "pmcid": "PMC9900090"}]\n-->\n',
            }]),
            encoding="utf-8",
        )
        monkeypatch.setattr(Registry, "load", classmethod(lambda cls, *a, **kw: reg))
        monkeypatch.setattr(reg, "close", lambda: None)
        assert triage.main(["--issues-json", str(leaked_issues)]) == 1
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "TriageSecretToken99" not in cap.err
    finally:
        reg.close()


def test_remaining_guard_and_boundary_cases(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)
    # _issue_has_pmcid_sighting stops cleanly after <100 comments on page 1 (tp_no_page_stop)
    fake_gh_api.comments_by_number[777] = [{"body": "unrelated note"}]
    assert term_proposals._issue_has_pmcid_sighting(
        "Harlan144/Agents4Bio",
        {"number": 777, "pmcids": set(), "body": "", "comments_count": 1},
        "PMC9900777",
    ) is False
    assert sum(1 for r in fake_gh_api.requests if "/777/comments" in r["path"]) == 1

    # Cache inside a git working tree is refused (tp_cache_in_git_tree)
    git_cache = tmp_path / "git_cache_repo"
    (git_cache / ".git").mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(git_cache / "cache"))
    assert term_proposals._cache_file_path("Harlan144/Agents4Bio", term_proposals.GITHUB_API) is None

    # Direct check_non_reuse_quote_safety rejects quoted snippets (tp_quoted_snippet_off)
    with pytest.raises(term_proposals.TermProposalError, match="quotation-marked"):
        term_proposals.check_non_reuse_quote_safety(
            access_status="free_to_read_no_reuse",
            quote=None,
            reason='Copied "exact phrase from paper" verbatim.',
            short_anchor=None,
            texts_to_scan=["MG132"],
            paper_text="Some unrelated cached full text.",
        )

    # Spaced blocklist variant (tp_blocklist_nospace_off), exact 4-char gene symbol (tp_short_symbol_lt4), 2-gene paralog (tp_paralog_gt2)
    assert term_proposals.is_blocklisted_label("w t") is True
    with pytest.raises(term_proposals.TermProposalError, match="<= 4-char"):
        term_proposals.suggest_term(
            pmcid="PMC9100090",
            kind="gene",
            label="STAT",
            taxon="NCBITaxon:9606",
            proposal_type="new_ontology_term",
            reason="Four-char gene symbol must be blocked.",
            access_status="open_access_reuse",
            reg=repo_reg,
            dry_run=True,
        )
    p2_repo, p2_reg_dir = _make_synth_registry_repo(tmp_path / "paralog2_repo")
    # Add two genes sharing a 5-char synonym 'AKTXX' so len > 4 and multi_hits == 2
    two_genes = [
        {"id": "ENSG00000142208", "type": "gene", "name": "AKT1", "taxon": "NCBITaxon:9606", "synonyms": ["AKTXX"]},
        {"id": "ENSG00000105221", "type": "gene", "name": "AKT2", "taxon": "NCBITaxon:9606", "synonyms": ["AKTXX"]},
    ]
    terms_sha = _write_gz(p2_reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in two_genes) + "\n")
    man2 = yaml.safe_load((p2_reg_dir / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    man2["snapshot"]["sha256"] = terms_sha
    (p2_reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(man2), encoding="utf-8")
    reg_p2 = Registry.load(repo_root=p2_repo)
    try:
        with pytest.raises(term_proposals.TermProposalError, match="matches multiple genes"):
            term_proposals.validate_and_build_item(
                reg=reg_p2,
                pmcid="PMC9100092",
                kind="protein",
                label="AKTXX",
                proposal_type="synonym_or_alias_for_existing_id",
                candidate_curie="ENSG00000142208",
                taxon="NCBITaxon:9606",
                reason="Ambiguous 2-gene symbol test.",
                access_status="open_access_reuse",
            )
    finally:
        reg_p2.close()

    # Cap at MAX_PROPOSALS_PER_ISSUE == 20 in --from-paper (tp_cap_removed)
    pdir22 = _write_fixture_paper(
        tmp_path,
        "PMC9100093",
        access_status="open_access_reuse",
        claims=[
            {
                "claim_id": f"PMC9100093.c{i:02d}",
                "subject": {"kind": "chemical", "label": f"NovelProbeCompound{i:02d}"},
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "cell viability"},
            }
            for i in range(22)
        ],
    )
    res_cap = term_proposals.suggest_term(from_paper=pdir22, reg=repo_reg, dry_run=True, use_cache=False)
    assert len(res_cap["items"]) == term_proposals.MAX_PROPOSALS_PER_ISSUE
    assert res_cap["truncated_count"] == 2

    # Registry boundary checks: dup id (reg_dup_id_ok), symlink (reg_symlink_ok), label conflict (reg_v1_term_label_conflicts)
    dup_id_repo, _ = _make_synth_registry_repo(
        tmp_path / "dup_id_repo",
        curated_yaml=yaml.safe_dump({
            "schema_version": "0.1",
            "synonyms": [
                {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["AliasAlpha"]},
                {"id": "CHEBI:75142", "type": "chemical", "add_synonyms": ["AliasBeta"]},
            ],
        }),
    )
    with pytest.raises(RuntimeError, match="duplicate id"):
        Registry.load(repo_root=dup_id_repo)
    sym_repo, sym_reg_dir = _make_synth_registry_repo(tmp_path / "sym_curated_repo")
    target_yaml = tmp_path / "outside_curated.yaml"
    target_yaml.write_text("schema_version: '0.1'\nsynonyms: []\n", encoding="utf-8")
    (sym_reg_dir / "curated_synonyms.yaml").symlink_to(target_yaml)
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(repo_root=sym_repo)
    conf_repo, conf_reg_dir = _make_synth_registry_repo(tmp_path / "conflict_seed_repo")
    (conf_reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "terms": [{"id": "CHEBI:75142", "type": "chemical", "name": "Different Seed Name", "synonyms": []}],
            "relations": [],
        }),
        encoding="utf-8",
    )
    reg_conf = Registry.load(repo_root=conf_repo)
    try:
        assert reg_conf.v1_term("CHEBI:75142") is None
    finally:
        reg_conf.close()

    # Triage boundary checks: closed ignored (tri_closed_counted), existing gene table (tri_gene_table_ignored), 4-char gene (tri_short_gene_ok)
    closed_iss = triage.parse_issue_metadata({
        "number": 90,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/90",
        "state": "closed",
        "labels": [{"name": "term-proposal"}],
        "title": "[Term proposal] PMC9900095: chemical 'ClosedOnlyTerm'",
        "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900095\nitems: [{"proposal_type": "new_ontology_term", "target_kind": "chemical", "surface_label": "ClosedOnlyTerm", "pmcid": "PMC9900095"}]\n-->\n',
    })
    rep_closed = triage.triage_proposals(issues=[closed_iss], reg=repo_reg, include_closed=False)
    assert rep_closed["total_candidates"] == 0

    human_gene_table_iss = [
        triage.parse_issue_metadata({
            "number": 91 + i,
            "html_url": f"https://github.com/Harlan144/Agents4Bio/issues/{91 + i}",
            "state": "open",
            "user": {"login": f"user_{i}"},
            "labels": [{"name": "term-proposal"}],
            "title": f"[Term proposal] PMC990009{i}: species 'Homo sapiens'",
            "body": f'<!-- a4b-term-proposal:v1\npmcid: PMC990009{i}\nitems: [{{"proposal_type": "species_gene_table", "target_kind": "organism", "surface_label": "Homo sapiens", "pmcid": "PMC990009{i}", "candidate_curie": "NCBITaxon:9606", "taxon": "NCBITaxon:9606"}}]\n-->\n',
        })
        for i in range(4)
    ]
    short_gene_iss = triage.parse_issue_metadata({
        "number": 99,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/99",
        "state": "open",
        "labels": [{"name": "term-proposal"}],
        "title": "[Term proposal] PMC9900099: gene 'STAT'",
        "body": '<!-- a4b-term-proposal:v1\npmcid: PMC9900099\nitems: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "gene", "surface_label": "STAT", "pmcid": "PMC9900099", "candidate_curie": "ENSG00000142208", "taxon": "NCBITaxon:9606"}]\n-->\n',
    })
    rep_tri = triage.triage_proposals(issues=[*human_gene_table_iss, short_gene_iss], reg=repo_reg)
    by_tri = {r["canonical_label"]: r for r in rep_tri["candidates"]}
    assert by_tri["homo sapiens"]["disposition"] == "already_resolved_in_registry"
    assert by_tri["stat"]["disposition"] == "reject_paralog_ambiguous"


def test_r4_surviving_mutant_guards(
    tmp_path: Path,
    repo_reg: Registry,
    fake_gh_api: FakeGitHubServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)

    # 1. tp_no_body_leak_check: _submit_or_preview rejects leaks in rendered issue body before URL/gh
    leaking_item = term_proposals.TermProposalItem(
        proposal_type="new_ontology_term",
        target_kind="chemical",
        surface_label="ProbeMolecule99",
        pmcid="PMC9100095",
        reason="Leaked path " + "/Users" + "/alice_private/secret_file.txt",
        dedup_key="chemical:probemolecule99",
        keys=("chemical:probemolecule99",),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: pytest.fail("gh must not run when issue body contains a leak"),
    )
    with pytest.raises(term_proposals.TermProposalError, match="issue body"):
        term_proposals._submit_or_preview(
            repo="Harlan144/Agents4Bio",
            pmcid="PMC9100095",
            access_status="open_access_reuse",
            items=[leaking_item],
            dry_run=True,
            print_url=False,
        )

    # 2. tp_other_kind_allowed: kind 'other' hits its explicit rejection message
    with pytest.raises(term_proposals.TermProposalError, match="kind 'other' is rejected"):
        term_proposals.suggest_term(
            pmcid="PMC9100096",
            kind="other",
            label="hospitalised COVID-19 patients",
            reason="Cohort labels do not belong in the catalogue.",
            reg=repo_reg,
            dry_run=True,
        )

    # 3. reg_symlink_ok: dangling symlink for curated_synonyms.yaml is rejected by compute_v1_index_plan
    dangling_repo, dangling_reg_dir = _make_synth_registry_repo(tmp_path / "dangling_curated_repo")
    (dangling_reg_dir / "curated_synonyms.yaml").symlink_to(tmp_path / "missing_curated_target.yaml")
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(repo_root=dangling_repo)

    # 4. tri_patch_non_v1_ok: triage_proposals rejects any curated patch referencing a non-v1 term ID
    seed_repo, seed_reg_dir = _make_synth_registry_repo(tmp_path / "tri_non_v1_patch_repo")
    (seed_reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "terms": [
                {
                    "id": "WBPhenotype:0000061",
                    "type": "phenotype",
                    "name": "extended life span",
                    "synonyms": [],
                }
            ],
            "relations": [],
        }),
        encoding="utf-8",
    )
    seed_reg = Registry.load(repo_root=seed_repo)
    try:
        non_v1_iss = triage.parse_issue_metadata({
            "number": 120,
            "html_url": "https://github.com/Harlan144/Agents4Bio/issues/120",
            "state": "open",
            "labels": [{"name": "term-proposal"}],
            "title": "[Term proposal] PMC9900120: phenotype 'longevity increase'",
            "body": (
                "<!-- a4b-term-proposal:v1\npmcid: PMC9900120\n"
                'items: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "phenotype", "surface_label": "longevity increase", "pmcid": "PMC9900120", "candidate_curie": "WBPhenotype:0000061"}]\n-->\n'
            ),
        })
        with monkeypatch.context() as mp:
            mp.setattr(
                triage,
                "_evaluate_candidate",
                lambda **kw: (
                    "curated_synonym_ready",
                    "simulated non-v1 patch",
                    {"id": "WBPhenotype:0000061", "type": "phenotype", "add_synonyms": ["longevity increase"]},
                ),
            )
            with pytest.raises(triage.TriageError, match="non-v1 term ID"):
                triage.triage_proposals(issues=[non_v1_iss], reg=seed_reg, repo_root=seed_repo)
    finally:
        seed_reg.close()

    # 5. tri_short_gene_ok: <=4-char gene symbol without paralog hits still gets reject_paralog_ambiguous
    short_nonambig_iss = triage.parse_issue_metadata({
        "number": 121,
        "html_url": "https://github.com/Harlan144/Agents4Bio/issues/121",
        "state": "open",
        "labels": [{"name": "term-proposal"}],
        "title": "[Term proposal] PMC9900121: gene 'Zzzx'",
        "body": (
            "<!-- a4b-term-proposal:v1\npmcid: PMC9900121\n"
            'items: [{"proposal_type": "synonym_or_alias_for_existing_id", "target_kind": "gene", "surface_label": "Zzzx", "pmcid": "PMC9900121", "candidate_curie": "ENSG00000142208", "taxon": "NCBITaxon:9606"}]\n-->\n'
        ),
    })
    rep_short = triage.triage_proposals(issues=[short_nonambig_iss], reg=repo_reg)
    short_row = rep_short["candidates"][0]
    assert short_row["disposition"] == "reject_paralog_ambiguous"
    assert "<= 4 chars" in short_row["reason"]

    # 6. tp_anchor_cap_off: check_non_reuse_quote_safety rejects short_anchor > MAX_ANCHOR_WORDS directly
    with pytest.raises(term_proposals.TermProposalError, match="8-word limit"):
        term_proposals.check_non_reuse_quote_safety(
            access_status="free_to_read_no_reuse",
            quote=None,
            reason="Paraphrased justification.",
            short_anchor="one two three four five six seven eight nine",
            texts_to_scan=["MG132"],
            paper_text="Some unrelated cached full text.",
        )

    # 7. tp_anchor_cap_off_2: fast local short_anchor cap triggers before paper text fetch/lookup
    with monkeypatch.context() as mp:
        mp.setattr(
            term_proposals,
            "fetch_open_access_text",
            lambda *a, **kw: pytest.fail("fetch_open_access_text must not run when local short_anchor check rejects"),
        )
        with pytest.raises(term_proposals.TermProposalError, match="8-word limit"):
            term_proposals.validate_and_build_item(
                reg=repo_reg,
                pmcid="PMC9100097",
                kind="chemical",
                label="MG132",
                candidate_curie="CHEBI:75142",
                reason="CHEBI:75142 lacks MG132.",
                sentence_sha256="c" * 64,
                short_anchor="one two three four five six seven eight nine",
                access_status="free_to_read_no_reuse",
            )

    # 8. tp_symlink_yaml_ok: _read_yaml_no_alias refuses symlinked proposals YAML
    pdir = _write_fixture_paper(
        tmp_path,
        "PMC9100098",
        access_status="open_access_reuse",
        claims=[
            {
                "claim_id": "PMC9100098.c01",
                "subject": {"kind": "chemical", "label": "NovelProbeSymlink"},
                "predicate": "increases",
                "object": {"kind": "measured_outcome", "label": "cell viability"},
            }
        ],
    )
    props_target = tmp_path / "proposals_target.yaml"
    props_target.write_text(
        yaml.safe_dump({
            "proposals": [{
                "kind": "chemical",
                "label": "NovelProbeSymlink",
                "reason": "Testing symlinked YAML rejection.",
            }]
        }),
        encoding="utf-8",
    )
    sym_props = tmp_path / "sym_proposals.yaml"
    sym_props.symlink_to(props_target)
    with pytest.raises(term_proposals.TermProposalError, match="symlink"):
        term_proposals.suggest_term(
            from_paper=pdir,
            proposals_file=sym_props,
            reg=repo_reg,
            dry_run=True,
        )
