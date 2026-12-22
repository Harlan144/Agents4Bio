"""Shared pytest fixtures and test helpers for the Agents for Biology test suite."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import pytest
import yaml

from a4b import paper_text

if TYPE_CHECKING:
    from a4b.registry import Registry

REPO_ROOT = Path(__file__).resolve().parents[1]
OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
SYNTH_DISEASE = "MONDO:9999001"
SYNTH_DISEASE_LABEL = "synthetic fixture condition A"
HUMAN_TAXON = "NCBITaxon:9606"
REAL_CORPUS_PINNED_PAPERS: tuple[str, ...] = (
    "PMC1034/PMC10348954",
    "PMC1072/PMC10724693",
    "PMC1147/PMC11474080",
    "PMC1176/PMC11768510",
    "PMC1269/PMC12699754",
    "PMC1325/PMC13255847",
    "PMC1356/PMC13562413",
    "PMC1370/PMC13701923",
    "PMC1370/PMC13704230",
    "PMC1371/PMC13719796",
    "PMC1379/PMC13799533",
    "PMC1383/PMC13831616",
    "PMC3797/PMC3797560",
    "PMC4041/PMC4041451",
    "PMC5522/PMC5522034",
    "PMC5730/PMC5730846",
    "PMC5752/PMC5752196",
    "PMC6523/PMC6523994",
    "PMC7303/PMC7303179",
    "PMC7589/PMC7589977",
    "PMC9396/PMC9396789",
)
REAL_CORPUS_PINNED_DISEASES: tuple[str, ...] = (
    "MONDO:0001734",
    "MONDO:0004975",
    "MONDO:0005005",
    "MONDO:0005575",
)
FULL_CORPUS_TESTS_ENV = "A4B_FULL_CORPUS_TESTS"
MAX_CORPUS_SAMPLE = 60
_SampleT = TypeVar("_SampleT")


def select_corpus_sample(
    items: Sequence[_SampleT],
    *,
    max_items: int = MAX_CORPUS_SAMPLE,
    full_corpus: bool | None = None,
    pinned_keys: Collection[str] = (),
    key: Callable[[_SampleT], str] | None = None,
) -> list[_SampleT]:
    """Return items unchanged on small corpora or when A4B_FULL_CORPUS_TESTS=1, else a deterministic sample.

    When ``pinned_keys`` and ``key`` are supplied, matching items are always kept (in original order)
    and any remaining budget up to ``max_items`` is filled by evenly spaced stride across the rest.
    """
    if max_items <= 0:
        raise ValueError(f"max_items must be positive, got {max_items}")
    ordered = list(items)
    use_full = (
        os.environ.get(FULL_CORPUS_TESTS_ENV, "").strip() == "1"
        if full_corpus is None
        else full_corpus
    )
    if use_full or len(ordered) <= max_items:
        return ordered
    if pinned_keys and key is None:
        raise ValueError("key must be provided when pinned_keys is non-empty")
    if pinned_keys and key is not None:
        pin_set = set(pinned_keys)
        pinned = [item for item in ordered if key(item) in pin_set]
        if len(pinned) >= max_items:
            return pinned
        rest = [item for item in ordered if key(item) not in pin_set]
        budget = max_items - len(pinned)
        if len(rest) <= budget:
            return ordered
        if budget == 1:
            selected_rest = [rest[0]]
        else:
            idxs = sorted({(i * (len(rest) - 1)) // (budget - 1) for i in range(budget)})
            selected_rest = [rest[i] for i in idxs]
        selected_ids = {id(item) for item in pinned} | {id(item) for item in selected_rest}
        return [item for item in ordered if id(item) in selected_ids]
    if max_items == 1:
        return [ordered[0]]
    n = len(ordered)
    idxs = sorted({(i * (n - 1)) // (max_items - 1) for i in range(max_items)})
    return [ordered[i] for i in idxs]


@pytest.fixture(autouse=True)
def mirror_lists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests written against the Europe PMC fetch see a mirror that holds no paper, so they reach Europe PMC as before.
    tests/test_pmc_mirror.py puts the real listing back."""
    monkeypatch.setattr(paper_text, "_mirror_versions", lambda pmcid: [])


def _clear_sha_caches() -> None:
    for mod_name, attr in (("a4b.reviews", "_REVIEW_SHA_CACHE"), ("a4b.claims_hash", "_CONTENT_SHA_CACHE")):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            getattr(mod, attr).clear()


@pytest.fixture(autouse=True)
def clear_claims_sha_caches() -> Iterator[None]:
    """Clear module-level claims SHA caches around every test so monkeypatched hashes never hit stale entries."""
    _clear_sha_caches()
    yield
    _clear_sha_caches()


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in fixture that blocks outbound socket connections and urllib requests."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)


@pytest.fixture
def no_paper_text_network(no_network: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in fixture that blocks network sockets and paper_text HTTP fetches."""

    def refuse(*args: object, **kwargs: object) -> bytes:
        raise AssertionError(f"a test reached for the network: {args!r}")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


@pytest.fixture
def patch_synth_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in fixture wrapping Registry.load so CLI callers see synthetic OT terms."""
    from ot_synth_fixture import patch_registry_load

    patch_registry_load(monkeypatch)


@pytest.fixture(scope="session")
def session_reg() -> Iterator["Registry"]:
    """Session-scoped read-only Registry loaded from the repository root."""
    from a4b.registry import Registry

    reg = Registry.load(REPO_ROOT)
    try:
        yield reg
    finally:
        reg.close()


@pytest.fixture(scope="session")
def synth_reg() -> Iterator["Registry"]:
    """Session-scoped read-only Registry augmented with synthetic KAN-171 Open Targets terms."""
    from a4b.registry import Registry
    from ot_synth_fixture import with_synth_ot_registry

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    try:
        yield reg
    finally:
        reg.close()


def build_ot_views(
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    *,
    combine: list[str] | None = None,
    fixture: Path = OT_FIXTURE,
    include_restricted_sources: bool = True,
) -> Path:
    """Build synthetic Open Targets tables and compile edge views into a temporary directory."""
    from a4b.compiler import compile_edge_views
    from a4b.imports import build_open_targets_tables

    out = tmp_path_factory.mktemp(name)
    build_open_targets_tables(fixture, out / "tables", include_restricted_sources=include_restricted_sources)
    compile_edge_views(out / "tables", out / "views", combine=combine)
    return out / "views"


@pytest.fixture(scope="session")
def views_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-scoped compiled edge views combining open_core and share_alike."""
    return build_ot_views(tmp_path_factory, "session_views_os", combine=["open_core", "share_alike"])


@pytest.fixture(scope="session")
def views_dir_all(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-scoped compiled edge views combining all four licence layers."""
    from a4b._common import LAYERS

    return build_ot_views(tmp_path_factory, "session_views_all", combine=list(LAYERS))


@pytest.fixture(scope="session")
def views_dir_open_core(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-scoped compiled edge views with combined open_core view."""
    return build_ot_views(tmp_path_factory, "session_views_oc", combine=["open_core"])


@pytest.fixture(scope="session")
def views_dir_uncombined(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-scoped compiled edge views without a combined view."""
    return build_ot_views(tmp_path_factory, "session_views_raw", combine=None)


def write_gz(path: Path, text: str) -> str:
    """Write deterministic gzip-compressed UTF-8 text and return its SHA-256 hex digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as f:
        f.write(text.encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_git(cwd: Path, *args: str) -> str:
    """Run git in cwd and return stripped stdout."""
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def init_git_repo(root: Path, *, branch: str = "main", commit_message: str = "initial") -> Path:
    """Initialize a test git repository with an initial commit on main and a papers/ dir."""
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, "init", "-q", "-b", branch)
    run_git(root, "config", "user.name", "Test Bot")
    run_git(root, "config", "user.email", "user@example.org")
    (root / "README.md").write_text("# test\n", encoding="utf-8")
    (root / "papers").mkdir(exist_ok=True)
    run_git(root, "add", "README.md")
    run_git(root, "commit", "-qm", commit_message)
    return root


def write_paper_entry(
    papers_root: Path,
    paper_id: str,
    *,
    schema_version: str = "0.2",
    n_claims: int = 1,
    contributor: str | None = "fake_alice",
    agent: str = "fake-agent",
    model: str = "fake-model",
    omit_provenance: bool = False,
    title: str | None = None,
    year: int | None = 2026,
    journal: str | None = "FAKE Journal",
    kind: str = "research",
    doi: str | None = None,
    include_doi: bool = True,
    use_pmcid: bool = True,
    authors: list[str] | None = None,
    access_status: str = "open_access_reuse",
    license_str: str = "CC-BY-4.0",
    retracted: bool = False,
    extra_paper: dict[str, Any] | None = None,
    disease_id: str | None = SYNTH_DISEASE,
    disease_label: str = SYNTH_DISEASE_LABEL,
    include_context_disease: bool = True,
    comparator_label: str = "FAKE_CONTROL",
    gene_id: str | None = None,
    gene_label: str | None = None,
    gene_label_prefix: str = "FAKE_GENE_",
    claim_id_width: int = 2,
    claim_id_prefix: str = "",
    claim_type: str = "qualitative_result",
    predicate: str = "differs_between",
    significance: str = "not_reported",
    author_certainty: str = "demonstrated",
    reported_stats: dict[str, Any] | None = None,
    qualifiers: dict[str, Any] | None = None,
    rests_on: str = "text",
    first_claim_rests_on: str | None = None,
    quote_txt: str | None = None,
    figure_or_table: str | None = None,
    dataset_ids: list[str] | None = None,
    anatomy_label: str = "FAKE_TISSUE",
    cell_type: list[dict[str, Any]] | None = None,
    empty_context_when_zero_claims: bool = False,
    sharded: bool = True,
    models_override: list[dict[str, Any]] | None = None,
    contexts_override: list[dict[str, Any]] | None = None,
    experiments_override: list[dict[str, Any]] | None = None,
    claims_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Write synthetic paper.yaml, experiments.yaml, and claims.yaml under papers_root."""
    dest = (papers_root / paper_id[:7] / paper_id) if sharded else (papers_root / paper_id)
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": schema_version, "paper_id": paper_id}

    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": kind,
        "pmcid": paper_id if use_pmcid else None,
    }
    if include_doi:
        paper_doc["doi"] = doi
    paper_doc.update(
        {
            "title": title if title is not None else f"FAKE study for {paper_id}",
            "year": year,
            "journal": journal,
            "access_status": access_status,
            "license": license_str,
            "retracted": retracted,
        }
    )
    if extra_paper:
        paper_doc.update(extra_paper)
    if authors is not None:
        paper_doc["authors"] = authors
    if not omit_provenance and contributor is not None:
        paper_doc["provenance"] = {
            "contributor": contributor,
            "agent": agent,
            "model": model,
        }

    ctx: dict[str, Any] = {
        "context_id": "ctx1",
        "taxon": HUMAN_TAXON,
        "anatomy": [{"kind": "anatomy", "label": anatomy_label}],
        "cell_type": cell_type if cell_type is not None else [],
        "model_system": "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if include_context_disease:
        ctx_disease: dict[str, Any] = {"kind": "disease", "label": disease_label}
        if disease_id is not None:
            ctx_disease["id"] = disease_id
        ctx["disease_state"] = ctx_disease
    contexts = contexts_override if contexts_override is not None else ([] if (empty_context_when_zero_claims and n_claims == 0) else [ctx])

    if experiments_override is not None:
        experiments = experiments_override
    elif empty_context_when_zero_claims and n_claims == 0:
        experiments = []
    else:
        exp_doc: dict[str, Any] = {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "cross_sectional",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
        if dataset_ids is not None:
            exp_doc["data_availability"] = {"kind": "deposited_accession", "accession_or_file": dataset_ids[0]}
            exp_doc["datasets"] = [
                {
                    "dataset_id": did,
                    "source_kind": "repository",
                    "repository": "GEO",
                    "described_as": "synthetic test dataset",
                    "locatable": True,
                    "use": "reused",
                }
                for did in dataset_ids
            ]
        experiments = [exp_doc]

    if claims_override is not None:
        claims = claims_override
    else:
        claims = []
        for i in range(n_claims):
            subj: dict[str, Any] = {
                "kind": "rna",
                "label": gene_label if gene_label is not None else f"{gene_label_prefix}{i + 1}",
            }
            if gene_id is not None:
                subj["id"] = gene_id
            obj: dict[str, Any] = {"kind": "disease", "label": disease_label}
            if disease_id is not None:
                obj["id"] = disease_id
            effective_rests_on = first_claim_rests_on if (first_claim_rests_on is not None and i == 0) else rests_on
            section = "Figure 1" if effective_rests_on in ("figure", "both") else "Results"
            locator: dict[str, Any] = {"section": section}
            if figure_or_table is not None:
                locator["figure_or_table"] = figure_or_table
            if quote_txt is not None:
                locator["quote"] = quote_txt
            claim_doc: dict[str, Any] = {
                "claim_id": f"{claim_id_prefix}c{i + 1:0{claim_id_width}d}",
                "subject": subj,
                "predicate": predicate,
                "object": obj,
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": comparator_label}},
                "context_id": "ctx1",
                "significance": significance,
                "claim_type": claim_type,
                "asserted_strength": "associational",
                "author_certainty": author_certainty,
                "backed_by": ["exp1"],
                "rests_on": effective_rests_on,
                "locator": locator,
            }
            if reported_stats is not None:
                claim_doc["reported_stats"] = reported_stats
            if qualifiers is not None:
                claim_doc["qualifiers"] = qualifiers
            claims.append(claim_doc)

    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump(
            {**head, "models": models_override if models_override is not None else [], "contexts": contexts, "experiments": experiments},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def write_review_file(folder: Path, doc: dict[str, Any], name: str | None = None) -> Path:
    """Write a peer review YAML file inside folder/reviews/."""
    path = folder / "reviews" / (name or doc["provenance"]["reviewer"].lower() + ".yaml")
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def build_data_doc(
    tables: list[dict[str, Any]],
    *,
    paper_id: str,
    contributor: str = "bob-data",
    contributor_id: int = 2002,
    agent: str = "test-agent",
    model: str = "test-model",
    submitted_at: str = "2026-12-05T14:20:00Z",
    registry_version: str = "2026-12-01",
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a synthetic data.yaml document matching data_schema_version 0.1."""
    from a4b.data_tables import DATA_SCHEMA_VERSION

    return {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_id,
        "a4b_version": "0.1.0",
        "registry_version": registry_version,
        "environment": environment or {"python": "3.13.1", "pandas": "2.2.3", "openpyxl": "3.1.5", "numpy": "2.1.3"},
        "provenance": {
            "contributor": contributor,
            "contributor_id": contributor_id,
            "agent": agent,
            "model": model,
            "submitted_at": submitted_at,
        },
        "skipped_method_performance_claims": 0,
        "tables": tables,
    }


def write_data_entry(
    paper_dir: Path,
    tables: list[dict[str, Any]],
    *,
    paper_id: str | None = None,
    contributor: str = "bob-data",
    contributor_id: int = 2002,
    agent: str = "test-agent",
    model: str = "test-model",
    submitted_at: str = "2026-12-05T14:20:00Z",
    registry_version: str = "2026-12-01",
    environment: dict[str, Any] | None = None,
) -> Path:
    """Write data.yaml into paper_dir and return paper_dir / 'data.yaml'."""
    paper_dir.mkdir(parents=True, exist_ok=True)
    doc = build_data_doc(
        tables,
        paper_id=paper_id or paper_dir.name,
        contributor=contributor,
        contributor_id=contributor_id,
        agent=agent,
        model=model,
        submitted_at=submitted_at,
        registry_version=registry_version,
        environment=environment,
    )
    out = paper_dir / "data.yaml"
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def make_mock_https_installer(
    monkeypatch: pytest.MonkeyPatch,
    site_cls: type[Any],
    *,
    record_headers: bool = True,
) -> Callable[..., Any]:
    """Install a monkeypatched urllib HTTPS opener backed by site_cls."""

    def install(*args: Any, **kwargs: Any) -> Any:
        site = site_cls(*args, **kwargs)

        class Connection:
            sock = None

            def __init__(self, host: str) -> None:
                self.host = host
                self.path = ""

            def set_debuglevel(self, level: int) -> None:
                pass

            def request(
                self,
                method: str,
                url: str,
                body: Any = None,
                headers: dict[str, str] | None = None,
                **req_kwargs: Any,
            ) -> None:
                self.path = url
                if record_headers and hasattr(site, "requests"):
                    site.requests.append((self.host, url, dict(headers or {})))

            def getresponse(self) -> http.client.HTTPResponse:
                status, payload = site.answer(self.host, self.path)
                if isinstance(status, Exception):
                    raise status
                body = status if isinstance(status, bytes) else json.dumps(payload).encode()
                status_line = "200 OK" if isinstance(status, bytes) else status
                raw = f"HTTP/1.1 {status_line}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                sock = type("Socket", (), {"makefile": lambda self, mode: io.BytesIO(raw)})()
                response = http.client.HTTPResponse(sock)
                response.begin()
                return response

            def close(self) -> None:
                pass

        monkeypatch.setattr(
            urllib.request.HTTPSHandler,
            "https_open",
            lambda self, req: self.do_open(lambda host, **kw: Connection(host), req),
        )
        monkeypatch.setattr(
            urllib.request.HTTPHandler,
            "http_open",
            lambda self, req: pytest.fail(f"a plain http request was made: {req.full_url}"),
        )
        return site

    return install


def build_kan129_site(
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    views_dir: Path,
    synth_reg: "Registry",
    *,
    site_url: str = "https://example.org",
    with_specimens: bool = True,
) -> tuple[Path, Path, Path, Path]:
    """Export synthetic KAN-129 paper and build site_dir (+ spec_dir) for UI tests.

    Returns (base, exp_dir, site_dir, spec_dir).
    """
    from a4b.site import export_site_data
    from ot_synth_fixture import stage_synth_kan129_papers

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import web.build as web_build

    base = tmp_path_factory.mktemp(name)
    exp_dir = base / "export"
    site_dir = base / "dist"
    spec_dir = base / "specimens"
    stage_synth_kan129_papers(base, licence="CC-BY-4.0")
    export_site_data([SYNTH_DISEASE], base / "papers", views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url=site_url)
    if with_specimens:
        web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT, site_url=site_url)
    return base, exp_dir, site_dir, spec_dir


def _stage_real_corpus_papers(
    source_root: Path,
    dest_root: Path,
    *,
    pinned_papers: tuple[str, ...] = REAL_CORPUS_PINNED_PAPERS,
) -> int:
    """Copy the exact pinned paper subset into dest_root without scanning source_root."""
    if not pinned_papers:
        raise ValueError("pinned_papers must not be empty")
    if len(set(pinned_papers)) != len(pinned_papers):
        raise ValueError("pinned_papers must not contain duplicates")

    missing = [rel for rel in pinned_papers if not (source_root / rel / "paper.yaml").is_file()]
    if missing:
        raise RuntimeError(
            f"missing pinned real-corpus paper(s) under {source_root}: {', '.join(missing)}"
        )

    dest_root.mkdir(parents=True, exist_ok=True)
    for rel in pinned_papers:
        shutil.copytree(source_root / rel, dest_root / rel)
    return len(pinned_papers)


def _select_real_corpus_diseases(
    all_folders: list[str],
    all_curies: list[str],
    *,
    pinned_diseases: tuple[str, ...] = REAL_CORPUS_PINNED_DISEASES,
    full_corpus: bool = False,
) -> list[tuple[str, str]]:
    """Select all diseases in full-corpus mode or the exact pinned disease set."""
    pairs = list(zip(all_folders, all_curies, strict=True))
    if full_corpus:
        return pairs
    if not pinned_diseases:
        raise ValueError("pinned_diseases must not be empty")
    if len(set(pinned_diseases)) != len(pinned_diseases):
        raise ValueError("pinned_diseases must not contain duplicates")
    by_curie = {curie: folder for folder, curie in pairs}
    missing = [curie for curie in pinned_diseases if curie not in by_curie]
    if missing:
        raise RuntimeError(f"missing pinned real-corpus disease(s): {', '.join(missing)}")
    return [(by_curie[curie], curie) for curie in pinned_diseases]


def _build_real_corpus_site_bundle(
    base: Path,
    session_reg: "Registry",
    *,
    repo_root: Path = REPO_ROOT,
    pinned_papers: tuple[str, ...] = REAL_CORPUS_PINNED_PAPERS,
    pinned_diseases: tuple[str, ...] = REAL_CORPUS_PINNED_DISEASES,
) -> dict[str, Any]:
    """Build real-corpus views, site export, map SQLite release, and static site into base."""
    raw_papers_root = os.environ.get("A4B_TEST_PAPERS_ROOT", "").strip()
    source_papers_root = Path(raw_papers_root) if raw_papers_root else (repo_root / "papers")
    if raw_papers_root and not source_papers_root.is_dir():
        raise RuntimeError(f"A4B_TEST_PAPERS_ROOT does not exist: {source_papers_root}")
    if not source_papers_root.is_dir() or not (repo_root / "imports" / "open_targets_open_core").is_dir():
        pytest.skip("real corpus papers/ or imports/open_targets_open_core/ not present")
    if not (repo_root / "registry" / "build" / "registry_v1.sqlite").is_file():
        pytest.skip("registry_v1.sqlite not present")

    from a4b import compiler as a4b_compiler
    from a4b import diseases as a4b_diseases
    from a4b.site import export_site_data

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    import web.build as web_build

    t0 = time.perf_counter()
    full_corpus = os.environ.get("A4B_TEST_FULL_CORPUS", "").strip() == "1"
    views_real = base / "views"
    exp_dir = base / "export"
    bundle_dir = base / "bundle"
    rel_dir = bundle_dir / "map"
    site_dir = bundle_dir / "site"

    t_stage0 = time.perf_counter()
    if full_corpus:
        papers_dir = source_papers_root
        paper_count = sum(1 for _ in papers_dir.rglob("paper.yaml"))
    else:
        papers_dir = base / "papers"
        paper_count = _stage_real_corpus_papers(source_papers_root, papers_dir, pinned_papers=pinned_papers)
    stage_s = round(time.perf_counter() - t_stage0, 3)

    all_folders = a4b_diseases.load_disease_folders(repo_root)
    all_curies = a4b_diseases.load_disease_curies(repo_root)
    selected_pairs = _select_real_corpus_diseases(
        all_folders,
        all_curies,
        pinned_diseases=pinned_diseases,
        full_corpus=full_corpus,
    )
    folders = [f for f, _ in selected_pairs]
    curies = [c for _, c in selected_pairs]

    t_views0 = time.perf_counter()
    src_dirs = [repo_root / "imports" / "open_targets_open_core" / d for d in folders]
    a4b_compiler.materialize_open_core_views(src_dirs, views_real)
    views_s = round(time.perf_counter() - t_views0, 3)

    skip_git = not full_corpus
    t_export0 = time.perf_counter()
    summary = export_site_data(
        curies,
        papers_dir,
        views_real,
        exp_dir,
        reg=session_reg,
        release_dir=rel_dir,
        repo_root=repo_root,
        skip_git_history=skip_git,
    )
    export_s = round(time.perf_counter() - t_export0, 3)
    built_at = str((summary.get("map_release") or {}).get("built_at") or "2026-12-08T12:00:00Z")
    t_build0 = time.perf_counter()
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=repo_root,
        built_at=built_at,
        site_url="https://agents4bio.com",
        papers_root=papers_dir,
        skip_git_history=skip_git,
    )
    build_s = round(time.perf_counter() - t_build0, 3)
    total_s = round(time.perf_counter() - t0, 3)
    return {
        "views_dir": views_real,
        "exp_dir": exp_dir,
        "rel_dir": rel_dir,
        "site_dir": site_dir,
        "bundle_dir": bundle_dir,
        "papers_dir": papers_dir,
        "paper_count": paper_count,
        "built_at": built_at,
        "summary": summary,
        "full_corpus": full_corpus,
        "skip_git_history": skip_git,
        "timings_s": {
            "stage_s": stage_s,
            "views_s": views_s,
            "export_s": export_s,
            "build_s": build_s,
            "total_s": total_s,
        },
    }


@pytest.fixture(scope="session")
def real_corpus_site_bundle(
    tmp_path_factory: pytest.TempPathFactory,
    session_reg: "Registry",
) -> dict[str, Any]:
    """Session-scoped read-only real-corpus export, map SQLite release, and static site build.

    Shared across read-only real-corpus tests so a deterministic pinned subset (21 papers, 4 diseases)
    is staged and exported once per worker session without scanning papers/, keeping staging O(1) as
    papers/ grows. Set A4B_TEST_FULL_CORPUS=1 to opt into running the full corpus (with
    skip_git_history=False), or A4B_TEST_PAPERS_ROOT to point at an alternate papers/ tree. Returns
    per-phase timing telemetry in ``timings_s``. Tests MUST treat the returned directories as strictly
    read-only.
    """
    base = tmp_path_factory.mktemp("real_corpus_site_bundle")
    return _build_real_corpus_site_bundle(base, session_reg)
