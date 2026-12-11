"""KAN-181: external taxonomy release fetch, isolated cache, opt-in online lookup, and taxon ranking."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from a4b import _release, cli, taxonomy_release  # noqa: E402
from a4b.registry import INDEX_ENV, TAXONOMY_DIR_ENV, Registry  # noqa: E402
from a4b.taxonomy_release import (  # noqa: E402
    DEFAULT_GITHUB_REPO,
    TAXONOMY_ASSET_NAME,
    TAXONOMY_META_ASSET_NAME,
    TAXONOMY_RELEASE_TAG,
    TAXONOMY_SHA_ASSET_NAME,
    TAXONOMY_SQLITE_NAME,
    TaxonomyOnlineError,
    TaxonomyReleaseError,
    build_taxonomy_release_bundle,
    default_taxonomy_cache_dir,
    download_taxonomy,
    lookup_taxon_online,
    open_cached_taxonomy_db,
)


@pytest.fixture(autouse=True)
def isolate_and_block_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.delenv(TAXONOMY_DIR_ENV, raising=False)
    monkeypatch.delenv(INDEX_ENV, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))


def _write_gz(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as f:
        f.write(text.encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _competing_taxonomy_records() -> list[dict]:
    records = [
        {"id": "NCBITaxon:9606", "type": "taxon", "name": "Homo sapiens", "rank": "species", "source": "NCBI", "synonyms": ["human"]},
        {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus", "rank": "species", "source": "NCBI", "synonyms": ["house mouse", "mouse"]},
        {"id": "NCBITaxon:10116", "type": "taxon", "name": "Rattus norvegicus", "rank": "species", "source": "NCBI", "synonyms": ["rat", "Norway rat"]},
        {"id": "NCBITaxon:7955", "type": "taxon", "name": "Danio rerio", "rank": "species", "source": "NCBI", "synonyms": ["zebrafish"]},
        {"id": "NCBITaxon:3702", "type": "taxon", "name": "Arabidopsis thaliana", "rank": "species", "source": "NCBI", "synonyms": ["mouse-ear cress"]},
        {"id": "NCBITaxon:7227", "type": "taxon", "name": "Drosophila melanogaster", "rank": "species", "source": "NCBI", "synonyms": ["fruit fly"]},
        # Deliberately omit "worm" from C. elegans taxonomy dump to mirror real NCBI Taxonomy (where "worm" lives in seed_terms.yaml).
        {"id": "NCBITaxon:6239", "type": "taxon", "name": "Caenorhabditis elegans", "rank": "species", "source": "NCBI", "synonyms": ["Rhabditis elegans"]},
        {"id": "NCBITaxon:4932", "type": "taxon", "name": "Saccharomyces cerevisiae", "rank": "species", "source": "NCBI", "synonyms": ["baker's yeast", "brewer's yeast"]},
        # Deliberately give N. furzeri only "turquoise killifish" while competitors have exact synonym "killifish".
        {"id": "NCBITaxon:105023", "type": "taxon", "name": "Nothobranchius furzeri", "rank": "species", "source": "NCBI", "synonyms": ["turquoise killifish"]},
        {"id": "NCBITaxon:8078", "type": "taxon", "name": "Fundulus heteroclitus", "rank": "species", "source": "NCBI", "synonyms": ["Atlantic killifish", "killifish"]},
        {"id": "NCBITaxon:34780", "type": "taxon", "name": "Fundulus lima", "rank": "species", "source": "NCBI", "synonyms": ["killifish"]},
        {"id": "NCBITaxon:8076", "type": "taxon", "name": "Cyprinodontidae", "rank": "family", "source": "NCBI", "synonyms": ["killifishes"]},
        # Competing worm taxa (exact synonym + >10 prefix matches)
        {"id": "NCBITaxon:900101", "type": "taxon", "name": "Vermis ficta", "rank": "species", "source": "NCBI", "synonyms": ["worm"]},
        {"id": "NCBITaxon:8220", "type": "taxon", "name": "Gobiidae", "rank": "family", "source": "NCBI", "synonyms": ["wormfishes"]},
        {"id": "NCBITaxon:93877", "type": "taxon", "name": "Wormaldia", "rank": "genus", "source": "NCBI", "synonyms": []},
        {"id": "NCBITaxon:182932", "type": "taxon", "name": "Helmitheros vermivorum", "rank": "species", "source": "NCBI", "synonyms": ["worm-eating warbler"]},
        # Competing model-organism taxa
        {"id": "NCBITaxon:10114", "type": "taxon", "name": "Rattus", "rank": "genus", "source": "NCBI", "synonyms": ["rat", "rats"]},
        {"id": "NCBITaxon:10088", "type": "taxon", "name": "Mus", "rank": "genus", "source": "NCBI", "synonyms": ["mice", "mouse"]},
        {"id": "NCBITaxon:111295", "type": "taxon", "name": "Yeast two-hybrid vector pC-ACT.1", "rank": "species", "source": "NCBI", "synonyms": ["yeast 2-hybrid vector pC-ACT.1"]},
        {"id": "NCBITaxon:41956", "type": "taxon", "name": "Amanita muscaria", "rank": "species", "source": "NCBI", "synonyms": ["fly agaric"]},
        {"id": "NCBITaxon:562", "type": "taxon", "name": "Escherichia coli", "rank": "species", "source": "NCBI", "synonyms": ["E. coli", "Bacillus coli"]},
        {"id": "NCBITaxon:1434323", "type": "taxon", "name": "Escherichia phage HY01", "rank": "no rank", "source": "NCBI", "synonyms": ["e. coli O157:H7 bacteriophage HY01"]},
        {"id": "NCBITaxon:3701", "type": "taxon", "name": "Arabidopsis", "rank": "genus", "source": "NCBI", "synonyms": []},
        {"id": "NCBITaxon:1907210", "type": "taxon", "name": "Human adenovirus sp.", "rank": "species", "source": "NCBI", "synonyms": []},
        {"id": "NCBITaxon:3706871", "type": "taxon", "name": "Zebrafish jaw poxvirus", "rank": "species", "source": "NCBI", "synonyms": []},
    ]
    for i in range(12):
        records.append({
            "id": f"NCBITaxon:9100{i:02d}",
            "type": "taxon",
            "name": f"Wormaldia sp. {i:02d}",
            "rank": "species",
            "source": "NCBI",
            "synonyms": [f"worm-like sp. {i:02d}"],
        })
    return records


def _make_synth_repo(root: Path, *, with_taxonomy_dir: Path | None = None) -> tuple[Path, Path, str]:
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    seed_doc = {
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "terms": [
            {"id": "NCBITaxon:9606", "type": "taxon", "name": "Homo sapiens", "synonyms": ["human"]},
            {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus", "synonyms": ["mouse", "C57BL/6J"]},
            {"id": "NCBITaxon:6239", "type": "taxon", "name": "Caenorhabditis elegans", "synonyms": ["worm", "C. elegans", "N2"]},
            {"id": "ENSG00000165699", "type": "gene", "name": "TSC1", "taxon": "NCBITaxon:9606", "synonyms": ["LAM"]},
        ],
        "relations": [],
    }
    (reg_dir / "seed_terms.yaml").write_text(yaml.safe_dump(seed_doc), encoding="utf-8")
    (root / "schema" / "v0.2").mkdir(parents=True, exist_ok=True)

    terms = [{"id": "ENSG00000165699", "type": "gene", "name": "TSC1", "taxon": "NCBITaxon:9606", "synonyms": ["LAM"]}]
    terms_sha = _write_gz(reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in terms) + "\n")

    listed_ids = [
        "NCBITaxon:9606",
        "NCBITaxon:10090",
        "NCBITaxon:10116",
        "NCBITaxon:7955",
        "NCBITaxon:3702",
        "NCBITaxon:7227",
        "NCBITaxon:6239",
        "NCBITaxon:4932",
    ]
    all_records = {r["id"]: r for r in _competing_taxonomy_records()}
    species_taxa = [all_records[tid] for tid in listed_ids]
    taxa_sha = _write_gz(
        reg_dir / "registry_v1_species_taxa.jsonl.gz",
        "\n".join(json.dumps(r) for r in species_taxa) + "\n",
    )
    orth_header = (
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n"
    )
    orth_sha = _write_gz(reg_dir / "registry_v1_orthologs.tsv.gz", orth_header)
    tax_jsonl = "\n".join(json.dumps(r) for r in all_records.values()) + "\n"
    tax_dir = with_taxonomy_dir or (root.parent / "ext_taxonomy")
    tax_sha = _write_gz(tax_dir / TAXONOMY_ASSET_NAME, tax_jsonl)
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
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": taxa_sha},
        "taxonomy": {"file": TAXONOMY_ASSET_NAME, "sha256": tax_sha},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return root, tax_dir, tax_sha


class _FakeResponse(io.BytesIO):
    def __init__(self, initial_bytes: bytes = b"", *, require_bounded_read: bool = False) -> None:
        super().__init__(initial_bytes)
        self.require_bounded_read = require_bounded_read

    def read(self, size: int | None = -1) -> bytes:
        if self.require_bounded_read and (size is None or size < 0):
            raise AssertionError("unbounded resp.read() called")
        return super().read(size)

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _install_fake_release(monkeypatch: pytest.MonkeyPatch, files_by_name: dict[str, bytes]) -> list[str]:
    fetched: list[str] = []

    def fake_urlopen(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> _FakeResponse:
        allowed = taxonomy_release.ALLOWED_RELEASE_HOSTS | extra_hosts
        taxonomy_release._validate_https_url(
            url, allowed_hosts=allowed, error_cls=TaxonomyReleaseError, label="release"
        )
        fetched.append(url)
        name = url.rsplit("/", 1)[-1]
        if name not in files_by_name:
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
        return _FakeResponse(files_by_name[name], require_bounded_read=name.endswith(".sha256"))

    monkeypatch.setattr(taxonomy_release, "_urlopen_release", fake_urlopen)
    return fetched


def _assert_clean_rankings(reg: Registry) -> None:
    worm_hits = reg.lookup_taxon("worm", limit=10)
    assert worm_hits[0]["id"] == "NCBITaxon:6239"
    assert worm_hits[0]["name"] == "Caenorhabditis elegans"

    killi_hits = reg.lookup_taxon("killifish", limit=10)
    assert killi_hits[0]["id"] == "NCBITaxon:105023"
    assert killi_hits[0]["name"] == "Nothobranchius furzeri"
    assert {"NCBITaxon:8078", "NCBITaxon:34780"} <= {h["id"] for h in killi_hits[1:]}

    assert reg.lookup_taxon("rat", limit=5)[0]["id"] == "NCBITaxon:10116"
    assert reg.lookup_taxon("yeast", limit=5)[0]["id"] == "NCBITaxon:4932"
    assert reg.lookup_taxon("mouse", limit=5)[0]["id"] == "NCBITaxon:10090"
    assert reg.lookup_taxon("human", limit=5)[0]["id"] == "NCBITaxon:9606"
    assert reg.lookup_taxon("zebrafish", limit=5)[0]["id"] == "NCBITaxon:7955"
    assert reg.lookup_taxon("fly", limit=5)[0]["id"] == "NCBITaxon:7227"
    assert reg.lookup_taxon("e. coli", limit=5)[0]["id"] == "NCBITaxon:562"
    assert reg.lookup_taxon("Escherichia ph", limit=5)[0]["id"] == "NCBITaxon:1434323"
    ara_hits = reg.lookup_taxon("arabidopsis", limit=5)
    assert [h["id"] for h in ara_hits[:2]] == ["NCBITaxon:3701", "NCBITaxon:3702"]


def test_worm_killifish_and_core_rankings_with_competing_taxonomy_dump(tmp_path: Path) -> None:
    repo, tax_dir, _ = _make_synth_repo(tmp_path / "repo")

    # 1. Default load keeps registry_v1.sqlite isolated and taxonomy_loaded() False
    default_reg = Registry.load(repo_root=repo)
    assert not default_reg.taxonomy_loaded()
    assert default_reg.lookup_taxon("worm")[0]["id"] == "NCBITaxon:6239"
    assert default_reg.lookup_taxon("killifish")[0]["id"] == "NCBITaxon:105023"
    assert default_reg.lookup_taxon("arabidopsis")[0]["id"] == "NCBITaxon:3702"
    assert (repo / "registry" / "build" / "registry_v1.sqlite").is_file()
    assert not (repo / "registry" / "build" / "registry_v1_with_taxonomy.sqlite").exists()
    default_reg.close()

    # 2. Full taxonomy via --taxonomy-dir builds separate SQLite and keeps rankings clean
    reg_ext = Registry.load(repo_root=repo, taxonomy_dir=tax_dir)
    assert reg_ext.taxonomy_loaded()
    _assert_clean_rankings(reg_ext)
    assert (repo / "registry" / "build" / "registry_v1_with_taxonomy.sqlite").is_file()
    reg_ext.close()

    # 3. Full taxonomy via isolated user-cache taxonomy_v1.sqlite never writes registry_v1_with_taxonomy.sqlite
    (repo / "registry" / "build" / "registry_v1_with_taxonomy.sqlite").unlink()
    tax_db = open_cached_taxonomy_db(tax_dir, repo_root=repo)
    assert tax_db is not None
    assert (tax_dir / TAXONOMY_SQLITE_NAME).is_file()
    reg_cached = Registry.load(repo_root=repo, taxonomy_db=tax_db)
    assert reg_cached.taxonomy_loaded()
    _assert_clean_rankings(reg_cached)
    assert not (repo / "registry" / "build" / "registry_v1_with_taxonomy.sqlite").exists()
    reg_cached.close()

    # 4. Bounded _load_taxa refuses oversized lines
    import sqlite3 as _sqlite3
    from a4b.registry import _load_taxa

    giant_gz = tmp_path / "giant_line.jsonl.gz"
    _write_gz(
        giant_gz,
        json.dumps({"id": "NCBITaxon:99", "type": "taxon", "name": "A" * 256, "synonyms": []}) + "\n",
    )
    conn = _sqlite3.connect(":memory:")
    conn.executescript("CREATE TABLE taxa(id TEXT PRIMARY KEY, record TEXT); CREATE TABLE taxon_keys(key TEXT, id TEXT, rank INTEGER, tier INTEGER);")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("a4b.registry.TAXON_LINE_MAX_BYTES", 128)
        with pytest.raises(RuntimeError, match="taxon JSONL line exceeded 128 bytes"):
            _load_taxa(conn, giant_gz, set(), listed=False)
    conn.close()


def test_build_taxonomy_release_bundle_and_script(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, tax_dir, tax_sha = _make_synth_repo(tmp_path / "repo")
    src_gz = tax_dir / TAXONOMY_ASSET_NAME
    out_bundle = tmp_path / "release_bundle"

    built = build_taxonomy_release_bundle(
        src_gz,
        out_bundle,
        repo_root=repo,
        built_at="2026-12-09T12:00:00Z",
        build_commit="abc1234",
    )
    assert built["sha256"] == tax_sha
    assert built["release_tag"] == TAXONOMY_RELEASE_TAG
    assert Path(built["archive_path"]).is_file()
    assert Path(built["sha256_path"]).read_text(encoding="utf-8") == f"{tax_sha}  {TAXONOMY_ASSET_NAME}\n"
    meta = json.loads(Path(built["meta_path"]).read_text(encoding="utf-8"))
    assert meta["download_url"] == (
        f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{TAXONOMY_RELEASE_TAG}/{TAXONOMY_ASSET_NAME}"
    )
    assert meta["terms"] == len(_competing_taxonomy_records())

    # Mismatched manifest checksum fails loudly unless check_manifest=False
    bad_gz = tmp_path / "other.jsonl.gz"
    _write_gz(
        bad_gz,
        json.dumps({"id": "NCBITaxon:562", "type": "taxon", "name": "Escherichia coli", "synonyms": []}) + "\n",
    )
    with pytest.raises(TaxonomyReleaseError, match="does not match pinned"):
        build_taxonomy_release_bundle(bad_gz, tmp_path / "bad_out", repo_root=repo)

    # Protected repo paths AND any path inside a git working tree refused
    with pytest.raises(TaxonomyReleaseError, match="protected directory"):
        build_taxonomy_release_bundle(src_gz, repo / "registry", repo_root=repo)
    git_repo = tmp_path / "git_builder_repo"
    (git_repo / ".git").mkdir(parents=True)
    with pytest.raises(TaxonomyReleaseError, match="git working tree"):
        build_taxonomy_release_bundle(src_gz, git_repo / "other_out", repo_root=repo)

    # Later malformed record (missing synonyms) refused by builder
    later_bad_gz = tmp_path / "later_bad.jsonl.gz"
    _write_gz(
        later_bad_gz,
        json.dumps({"id": "NCBITaxon:1", "type": "taxon", "name": "root", "synonyms": []})
        + "\n"
        + json.dumps({"id": "NCBITaxon:2", "type": "taxon", "name": "Bacteria"})
        + "\n",
    )
    with pytest.raises(TaxonomyReleaseError, match="invalid synonyms list"):
        build_taxonomy_release_bundle(later_bad_gz, tmp_path / "later_bad_out", check_manifest=False)

    # CLI script in scripts/ works with --skip-manifest-check on standalone taxonomy gz
    script = REPO_ROOT / "scripts" / "build_taxonomy_release.py"
    script_out = tmp_path / "script_bundle"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--source",
            str(bad_gz),
            "--out-dir",
            str(script_out),
            "--skip-manifest-check",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    script_meta = json.loads(proc.stdout)
    assert script_meta["terms"] == 1
    assert (script_out / TAXONOMY_ASSET_NAME).is_file()
    assert (script_out / TAXONOMY_SHA_ASSET_NAME).is_file()
    assert (script_out / TAXONOMY_META_ASSET_NAME).is_file()
    capsys.readouterr()


def test_fetch_taxonomy_download_verify_cache_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, tax_dir, tax_sha = _make_synth_repo(tmp_path / "repo")
    bundle_dir = tmp_path / "bundle"
    built = build_taxonomy_release_bundle(tax_dir / TAXONOMY_ASSET_NAME, bundle_dir, repo_root=repo)
    gz_bytes = Path(built["archive_path"]).read_bytes()
    sha_bytes = Path(built["sha256_path"]).read_bytes()

    # 1. Happy path via CLI into XDG cache dir + cached fast path
    monkeypatch.chdir(repo)
    fetched = _install_fake_release(monkeypatch, {TAXONOMY_ASSET_NAME: gz_bytes, TAXONOMY_SHA_ASSET_NAME: sha_bytes})
    assert cli.main(["fetch-taxonomy", "--json"]) == 0
    res1 = json.loads(capsys.readouterr().out)
    cache_dir = default_taxonomy_cache_dir()
    assert res1["status"] == "downloaded"
    assert res1["sha256"] == tax_sha
    assert Path(res1["taxonomy_path"]) == cache_dir / TAXONOMY_ASSET_NAME
    assert (cache_dir / TAXONOMY_ASSET_NAME).is_file()
    assert len(fetched) == 2

    # Second run skips downloading the archive when SHA-256 already matches pinned manifest
    assert cli.main(["fetch-taxonomy", "--json"]) == 0
    res2 = json.loads(capsys.readouterr().out)
    assert res2["status"] == "cached"
    assert len(fetched) == 3  # only .sha256 fetched

    # Corrupting cached file on disk forces re-download instead of cached fast path
    (cache_dir / TAXONOMY_ASSET_NAME).write_bytes(b"corrupt")
    assert cli.main(["fetch-taxonomy", "--json"]) == 0
    res3 = json.loads(capsys.readouterr().out)
    assert res3["status"] == "downloaded"
    assert len(fetched) == 5

    # Cached taxonomy works immediately in CLI lookup-taxon without touching registry_v1.sqlite
    assert cli.main(["lookup-taxon", "e. coli"]) == 0
    ecoli_hits = json.loads(capsys.readouterr().out)
    assert ecoli_hits[0]["id"] == "NCBITaxon:562"
    assert (cache_dir / TAXONOMY_SQLITE_NAME).is_file()
    assert not (repo / "registry" / "build" / "registry_v1_with_taxonomy.sqlite").exists()

    # 2. Pinned manifest enforcement rejects swapped release (archive + matching .sha256)
    swapped_gz = gzip.compress(
        (json.dumps({"id": "NCBITaxon:99", "type": "taxon", "name": "Swapped", "synonyms": []}) + "\n").encode("utf-8")
    )
    swapped_sha = hashlib.sha256(swapped_gz).hexdigest()
    bad_cache = tmp_path / "bad_cache"
    _install_fake_release(
        monkeypatch,
        {
            TAXONOMY_SHA_ASSET_NAME: f"{swapped_sha}  {TAXONOMY_ASSET_NAME}\n".encode("utf-8"),
            TAXONOMY_ASSET_NAME: swapped_gz,
        },
    )
    with pytest.raises(TaxonomyReleaseError, match="does not match pinned"):
        download_taxonomy(out_dir=bad_cache, repo_root=repo)
    assert not (bad_cache / TAXONOMY_ASSET_NAME).exists()

    # 2b. Corrupt SHA-256 mismatch refuses placement and leaves no temp artifacts
    _install_fake_release(
        monkeypatch,
        {
            TAXONOMY_SHA_ASSET_NAME: sha_bytes,
            TAXONOMY_ASSET_NAME: gz_bytes[:-1] + (b"A" if gz_bytes[-1:] != b"A" else b"B"),
        },
    )
    with pytest.raises(TaxonomyReleaseError, match="SHA-256 mismatch"):
        download_taxonomy(out_dir=bad_cache, repo_root=repo)
    assert not (bad_cache / TAXONOMY_ASSET_NAME).exists()
    assert not list(bad_cache.glob(".*"))

    # 3. Malformed .sha256 refused
    _install_fake_release(
        monkeypatch,
        {TAXONOMY_SHA_ASSET_NAME: f"{tax_sha}  wrong_name.jsonl.gz\n".encode("utf-8"), TAXONOMY_ASSET_NAME: gz_bytes},
    )
    with pytest.raises(TaxonomyReleaseError, match="unexpected contents"):
        download_taxonomy(out_dir=bad_cache, repo_root=repo)

    # 4. Corrupt gzip stream / later malformed record refused even when manifest pin matches
    corrupt_bytes = b"not a valid gzip stream"
    corrupt_sha = hashlib.sha256(corrupt_bytes).hexdigest()
    manifest_path = repo / "registry" / "registry_v1_sources.yaml"
    orig_manifest = manifest_path.read_text(encoding="utf-8")
    try:
        manifest_obj = yaml.safe_load(orig_manifest)
        manifest_obj["taxonomy"]["sha256"] = corrupt_sha
        manifest_path.write_text(yaml.safe_dump(manifest_obj), encoding="utf-8")
        _install_fake_release(
            monkeypatch,
            {
                TAXONOMY_SHA_ASSET_NAME: f"{corrupt_sha}  {TAXONOMY_ASSET_NAME}\n".encode("utf-8"),
                TAXONOMY_ASSET_NAME: corrupt_bytes,
            },
        )
        with pytest.raises(TaxonomyReleaseError, match="corrupt taxonomy gzip"):
            download_taxonomy(out_dir=bad_cache, repo_root=repo)
        assert not (bad_cache / TAXONOMY_ASSET_NAME).exists()

        later_bad_gz = gzip.compress(
            (
                json.dumps({"id": "NCBITaxon:1", "type": "taxon", "name": "root", "synonyms": []})
                + "\n"
                + json.dumps({"id": "NCBITaxon:2", "type": "taxon", "name": "Bacteria"})
                + "\n"
            ).encode("utf-8")
        )
        later_bad_sha = hashlib.sha256(later_bad_gz).hexdigest()
        manifest_obj["taxonomy"]["sha256"] = later_bad_sha
        manifest_path.write_text(yaml.safe_dump(manifest_obj), encoding="utf-8")
        _install_fake_release(
            monkeypatch,
            {
                TAXONOMY_SHA_ASSET_NAME: f"{later_bad_sha}  {TAXONOMY_ASSET_NAME}\n".encode("utf-8"),
                TAXONOMY_ASSET_NAME: later_bad_gz,
            },
        )
        with pytest.raises(TaxonomyReleaseError, match="invalid synonyms list"):
            download_taxonomy(out_dir=bad_cache, repo_root=repo)
    finally:
        manifest_path.write_text(orig_manifest, encoding="utf-8")

    # 5. Oversized archive and oversized .sha256 refused mid-stream
    with monkeypatch.context() as mp:
        mp.setattr(taxonomy_release, "MAX_SHA_BYTES", 8)
        _install_fake_release(monkeypatch, {TAXONOMY_ASSET_NAME: gz_bytes, TAXONOMY_SHA_ASSET_NAME: sha_bytes})
        with pytest.raises(TaxonomyReleaseError, match="exceeded 8 bytes"):
            download_taxonomy(out_dir=bad_cache, repo_root=repo)
    with monkeypatch.context() as mp:
        mp.setattr(taxonomy_release, "MAX_TAXONOMY_GZ_BYTES", 32)
        _install_fake_release(monkeypatch, {TAXONOMY_ASSET_NAME: gz_bytes, TAXONOMY_SHA_ASSET_NAME: sha_bytes})
        with pytest.raises(TaxonomyReleaseError, match="exceeded 32 bytes"):
            download_taxonomy(out_dir=bad_cache, repo_root=repo)

    # 6. Host allowlist, redirect safety, symlink refusal, and git-repo refusal
    with pytest.raises(TaxonomyReleaseError, match="untrusted release URL"):
        taxonomy_release._urlopen_release("http://github.com/Harlan144/Agents4Bio/x", timeout=5)
    with pytest.raises(TaxonomyReleaseError, match="untrusted release URL"):
        taxonomy_release._urlopen_release("https://evil.example.com/registry_v1_taxonomy.jsonl.gz", timeout=5)
    redir = taxonomy_release._AllowlistedRedirectHandler(
        taxonomy_release.ALLOWED_RELEASE_HOSTS, TaxonomyReleaseError, "release"
    )
    req = urllib.request.Request("https://github.com/Harlan144/Agents4Bio/releases/download/taxonomy-latest/x")
    with pytest.raises(TaxonomyReleaseError, match="untrusted release URL"):
        redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/z")  # type: ignore[arg-type]

    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(bad_cache)
    with pytest.raises(TaxonomyReleaseError, match="symlink"):
        download_taxonomy(out_dir=sym_dir)

    git_repo = tmp_path / "git_repo"
    (git_repo / ".git").mkdir(parents=True)
    with pytest.raises(TaxonomyReleaseError, match="git working tree"):
        download_taxonomy(out_dir=git_repo / "cache")

    # 7. Reject dot/dot-dot traversal segments in repo/tag and bounded gzip line/decompressed caps
    for bad_repo in ("../other", "owner/..", "owner/.", "./repo"):
        with pytest.raises(TaxonomyReleaseError, match="invalid GitHub repository"):
            download_taxonomy(out_dir=bad_cache, github_repo=bad_repo)
    for bad_tag in (".", "..", "v1..v2"):
        with pytest.raises(TaxonomyReleaseError, match="invalid release tag"):
            download_taxonomy(out_dir=bad_cache, release_tag=bad_tag)

    long_gz = tmp_path / "long_line.jsonl.gz"
    _write_gz(long_gz, "x" * 300 + "\n")
    with monkeypatch.context() as mp:
        mp.setattr(taxonomy_release, "MAX_TAXONOMY_LINE_BYTES", 128)
        with pytest.raises(TaxonomyReleaseError, match="line exceeded 128 bytes"):
            taxonomy_release._verify_taxonomy_gz_stream(long_gz)
    with monkeypatch.context() as mp:
        mp.setattr(taxonomy_release, "MAX_TAXONOMY_DECOMPRESSED_BYTES", 128)
        with pytest.raises(TaxonomyReleaseError, match="decompressed taxonomy archive exceeded 128 bytes"):
            taxonomy_release._verify_taxonomy_gz_stream(long_gz)


def test_lookup_taxon_offline_default_and_online_ncbi_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, _ = _make_synth_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)

    # 1. Offline default: zero network calls even when no local match exists
    def fail_online(*args: object, **kwargs: object) -> object:
        raise AssertionError("network must not be called without --online")

    monkeypatch.setattr(taxonomy_release, "_urlopen_ncbi", fail_online)
    assert cli.main(["lookup-taxon", "Ambystoma mexicanum"]) == 0
    out_offline = capsys.readouterr()
    assert json.loads(out_offline.out) == []
    assert "NCBI Taxonomy is not loaded" in out_offline.err

    # 2. --online skips NCBI when local curated/listed match exists
    assert cli.main(["lookup-taxon", "killifish", "--online"]) == 0
    killi = json.loads(capsys.readouterr().out)
    assert killi[0]["id"] == "NCBITaxon:105023"

    # 3. --online queries NCBI esearch + esummary for uncached organism names
    seen_urls: list[str] = []

    def fake_ncbi(url: str, *, timeout: int) -> _FakeResponse:
        taxonomy_release._validate_https_url(
            url, allowed_hosts=taxonomy_release.ALLOWED_NCBI_HOSTS, error_cls=TaxonomyOnlineError, label="NCBI"
        )
        seen_urls.append(url)
        if "esearch.fcgi" in url:
            payload = {"esearchresult": {"idlist": ["8296", "not_digits", "99999999"]}}
        else:
            payload = {
                "result": {
                    "uids": ["8296", "99999999"],
                    "8296": {
                        "uid": "8296",
                        "taxid": 8296,
                        "scientificname": "Ambystoma mexicanum",
                        "rank": "species",
                        "commonname": "axolotl",
                        "genbankcommonname": "axolotl",
                    },
                    "99999999": {"uid": "99999999", "error": "cannot get document summary"},
                }
            }
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(taxonomy_release, "_urlopen_ncbi", fake_ncbi)
    assert cli.main(["lookup-taxon", "axolotl", "--online"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    online_hits = json.loads(cap.out)
    assert online_hits == [
        {
            "id": "NCBITaxon:8296",
            "type": "taxon",
            "name": "Ambystoma mexicanum",
            "rank": "species",
            "source": "NCBI Taxonomy (E-utilities)",
            "synonyms": ["axolotl"],
        }
    ]
    assert len(seen_urls) == 2
    assert "esearch.fcgi" in seen_urls[0] and "esummary.fcgi" in seen_urls[1]

    # 4. --online with NCBITaxon:<id> skips esearch and queries esummary directly
    seen_urls.clear()
    assert cli.main(["lookup-taxon", "NCBITaxon:8296", "--online"]) == 0
    id_hits = json.loads(capsys.readouterr().out)
    assert id_hits[0]["id"] == "NCBITaxon:8296"
    assert len(seen_urls) == 1 and "esummary.fcgi" in seen_urls[0]

    # 5. --online rejects untrusted URLs, malformed/deeply nested JSON, oversized payloads, and HTTP errors
    with pytest.raises(TaxonomyOnlineError, match="untrusted NCBI URL"):
        taxonomy_release._urlopen_ncbi("https://evil.example.com/entrez/eutils/esearch.fcgi", timeout=5)

    monkeypatch.setattr(taxonomy_release, "_urlopen_ncbi", lambda url, *, timeout: _FakeResponse(b"{" * 200_000 + b"}" * 200_000))
    assert cli.main(["lookup-taxon", "axolotl", "--online"]) == 2
    assert "lookup-taxon --online failed:" in capsys.readouterr().err

    monkeypatch.setattr(taxonomy_release, "_urlopen_ncbi", lambda url, *, timeout: _FakeResponse(b"{bad json"))
    with pytest.raises(TaxonomyOnlineError, match="malformed JSON"):
        lookup_taxon_online("axolotl")

    with monkeypatch.context() as mp:
        mp.setattr(taxonomy_release, "MAX_ONLINE_BYTES", 32)
        mp.setattr(
            taxonomy_release,
            "_urlopen_ncbi",
            lambda url, *, timeout: _FakeResponse(b"x" * 64, require_bounded_read=True),
        )
        with pytest.raises(TaxonomyOnlineError, match="exceeded 32 bytes"):
            lookup_taxon_online("axolotl")

    def fail_http(url: str, *, timeout: int) -> _FakeResponse:
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=None)  # type: ignore[arg-type]

    monkeypatch.setattr(taxonomy_release, "_urlopen_ncbi", fail_http)
    assert cli.main(["lookup-taxon", "axolotl", "--online"]) == 2
    assert "lookup-taxon --online failed:" in capsys.readouterr().err
    assert lookup_taxon_online("") == []


def test_real_urllib_openers_enforce_allowlists_redirects_and_zero_ncbi_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import email.message
    import urllib.parse
    import urllib.response

    repo, tax_dir, tax_sha = _make_synth_repo(tmp_path / "repo")
    bundle = build_taxonomy_release_bundle(tax_dir / TAXONOMY_ASSET_NAME, tmp_path / "bundle", repo_root=repo)
    gz_bytes = Path(bundle["archive_path"]).read_bytes()
    sha_bytes = Path(bundle["sha256_path"]).read_bytes()

    routes: dict[str, tuple[int, object]] = {}
    attempts: list[tuple[str, str, str | None]] = []

    def fake_handler(scheme: str):
        def _open(self, req: urllib.request.Request):
            attempts.append((scheme, req.full_url, req.get_header("User-agent")))
            code, payload = routes[req.full_url]
            if code in (301, 302, 303, 307, 308):
                msg = email.message.Message()
                msg["Location"] = str(payload)
                resp = urllib.response.addinfourl(io.BytesIO(b""), msg, req.full_url, code)
                resp.msg = "Redirect"  # type: ignore[attr-defined]
                return resp
            resp = urllib.response.addinfourl(io.BytesIO(payload), email.message.Message(), req.full_url, code)
            resp.msg = "OK"  # type: ignore[attr-defined]
            return resp

        return _open

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", fake_handler("https"))
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", fake_handler("http"))

    # Release opener: allows github.com -> release-assets.githubusercontent.com; blocks NCBI or evil redirect
    sha_url = f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{TAXONOMY_RELEASE_TAG}/{TAXONOMY_SHA_ASSET_NAME}"
    gz_url = f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{TAXONOMY_RELEASE_TAG}/{TAXONOMY_ASSET_NAME}"
    redir_target = "https://release-assets.githubusercontent.com/assets/taxonomy.jsonl.gz"
    routes[sha_url] = (200, sha_bytes)
    routes[gz_url] = (302, redir_target)
    routes[redir_target] = (200, gz_bytes)

    res = download_taxonomy(out_dir=tmp_path / "real_cache", repo_root=repo)
    assert res["status"] == "downloaded" and res["sha256"] == tax_sha
    assert attempts and all(ua == "Python-urllib/3" for _, _, ua in attempts)

    for forbidden_target in (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
        "https://evil.example.com/archive.gz",
        "http://github.com/Harlan144/Agents4Bio/archive.gz",
    ):
        attempts.clear()
        routes[sha_url] = (302, forbidden_target)
        with pytest.raises(TaxonomyReleaseError, match="untrusted release URL"):
            download_taxonomy(out_dir=tmp_path / "bad_redir", repo_root=repo)
        assert all(forbidden_target not in u for _, u, _ in attempts)

    with pytest.raises(TaxonomyReleaseError, match="untrusted release URL"):
        taxonomy_release._urlopen_release("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", timeout=5)

    # NCBI opener: sends zero email/tool/api_key, blocks GitHub/evil redirects
    attempts.clear()
    esearch_url = f"{taxonomy_release.NCBI_ESEARCH_URL}?db=taxonomy&term=axolotl&retmode=json&retmax=10"
    esum_url = f"{taxonomy_release.NCBI_ESUMMARY_URL}?db=taxonomy&id=8296&retmode=json"
    routes[esearch_url] = (200, json.dumps({"esearchresult": {"idlist": ["8296", "not_digits"]}}).encode("utf-8"))
    routes[esum_url] = (
        200,
        json.dumps({"result": {"uids": ["8296"], "8296": {"uid": "8296", "taxid": 8296, "scientificname": "Ambystoma mexicanum", "rank": "species", "commonname": "axolotl"}}}).encode("utf-8"),
    )
    hits = lookup_taxon_online("axolotl")
    assert hits[0]["id"] == "NCBITaxon:8296"
    assert len(attempts) == 2
    for scheme, url, ua in attempts:
        assert scheme == "https"
        assert ua == "Python-urllib/3"
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert not ({"email", "tool", "api_key"} & set(qs))

    for forbidden_ncbi in (
        "https://github.com/Harlan144/Agents4Bio",
        "https://objects.githubusercontent.com/x",
        "https://evil.example.com/x",
        "http://eutils.ncbi.nlm.nih.gov/x",
    ):
        attempts.clear()
        routes[esearch_url] = (302, forbidden_ncbi)
        with pytest.raises(TaxonomyOnlineError, match="untrusted NCBI URL"):
            lookup_taxon_online("axolotl")
        assert all(forbidden_ncbi not in u for _, u, _ in attempts)

    with pytest.raises(TaxonomyOnlineError, match="untrusted NCBI URL"):
        taxonomy_release._urlopen_ncbi("https://github.com/Harlan144/Agents4Bio", timeout=5)


def test_cached_taxonomy_pin_trust_symlink_and_stale_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3 as _sqlite3

    repo, tax_dir, tax_sha = _make_synth_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)

    # 1. Symlinked empty cache dir does not break plain offline lookup-taxon
    real_empty = tmp_path / "bigdisk" / "taxonomy"
    real_empty.mkdir(parents=True)
    xdg_a4b = tmp_path / "xdg_sym" / "a4b"
    xdg_a4b.mkdir(parents=True)
    (xdg_a4b / "taxonomy").symlink_to(real_empty)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_sym"))
    assert cli.main(["lookup-taxon", "human"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "NCBITaxon:9606"

    # 2. HOME fallback works when XDG_CACHE_HOME is unset and never points inside CWD
    with monkeypatch.context() as mp:
        mp.delenv("XDG_CACHE_HOME", raising=False)
        mp.delenv(TAXONOMY_DIR_ENV, raising=False)
        fake_home = tmp_path / "fake_home"
        mp.setenv("HOME", str(fake_home))
        assert default_taxonomy_cache_dir() == fake_home / ".cache" / "a4b" / "taxonomy"

    # 3. Planted archive without .sha256 whose hash differs from pin is refused
    planted = tmp_path / "planted_cache"
    planted.mkdir()
    _write_gz(planted / TAXONOMY_ASSET_NAME, json.dumps({"id": "NCBITaxon:99", "type": "taxon", "name": "Fake", "synonyms": []}) + "\n")
    with pytest.raises(TaxonomyReleaseError, match="does not match pinned"):
        open_cached_taxonomy_db(planted, repo_root=repo)

    # 4. World-writable or wrong-owner taxonomy_v1.sqlite refused; stale index rebuilt on pin update
    clean_cache = tmp_path / "clean_cache"
    clean_cache.mkdir()
    (clean_cache / TAXONOMY_ASSET_NAME).write_bytes((tax_dir / TAXONOMY_ASSET_NAME).read_bytes())
    (clean_cache / TAXONOMY_SHA_ASSET_NAME).write_text(f"{tax_sha}  {TAXONOMY_ASSET_NAME}\n", encoding="utf-8")
    db = open_cached_taxonomy_db(clean_cache, repo_root=repo)
    assert db is not None
    db.close()

    db_path = clean_cache / TAXONOMY_SQLITE_NAME
    db_path.chmod(0o666)
    with pytest.raises(TaxonomyReleaseError, match="group- or world-writable"):
        open_cached_taxonomy_db(clean_cache, repo_root=repo)
    db_path.chmod(0o644)

    # Stale index is rebuilt when archive + pin change (kills m16)
    new_rec = {"id": "NCBITaxon:888888", "type": "taxon", "name": "Novelia updated", "rank": "species", "synonyms": []}
    new_sha = _write_gz(clean_cache / TAXONOMY_ASSET_NAME, json.dumps(new_rec) + "\n")
    (clean_cache / TAXONOMY_SHA_ASSET_NAME).write_text(f"{new_sha}  {TAXONOMY_ASSET_NAME}\n", encoding="utf-8")
    manifest_path = repo / "registry" / "registry_v1_sources.yaml"
    manifest_obj = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest_obj["taxonomy"]["sha256"] = new_sha
    manifest_path.write_text(yaml.safe_dump(manifest_obj), encoding="utf-8")
    rebuilt = open_cached_taxonomy_db(clean_cache, repo_root=repo)
    assert rebuilt is not None
    assert rebuilt.execute("SELECT id FROM taxa WHERE id = 'NCBITaxon:888888'").fetchone() == ("NCBITaxon:888888",)
    rebuilt.close()

    # Cache inside git repo refused by open_cached_taxonomy_db
    git_cache = tmp_path / "git_cache_repo" / "cache"
    (tmp_path / "git_cache_repo" / ".git").mkdir(parents=True)
    git_cache.mkdir(parents=True)
    _write_gz(git_cache / TAXONOMY_ASSET_NAME, json.dumps(new_rec) + "\n")
    with pytest.raises(TaxonomyReleaseError, match="git working tree"):
        open_cached_taxonomy_db(git_cache, repo_root=repo)


def test_taxonomy_release_workflow_matches_security_and_pin_invariants() -> None:
    wf_raw = (REPO_ROOT / ".github" / "workflows" / "taxonomy_release.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_raw)
    on_cfg = wf.get("on", wf.get(True))
    assert set(on_cfg.keys()) == {"workflow_dispatch"}
    assert wf["permissions"] == {}
    assert wf["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert wf["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert "sha256sum -c registry_v1_taxonomy.jsonl.gz.sha256" in wf_raw
    for job in wf["jobs"].values():
        for step in job["steps"]:
            if "run" in step:
                assert "${{" not in step["run"]


def test_taxonomy_release_imports_without_dataset_deps() -> None:
    from test_kan196_light_install import BLOCKER_PREAMBLE, HEAVY_PACKAGES

    code = (
        "import importlib, sys\n"
        "importlib.import_module('a4b.taxonomy_release')\n"
        f"leaked = sorted(set(sys.modules) & set({HEAVY_PACKAGES!r}))\n"
        "assert not leaked, f'heavy deps imported: {leaked}'\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", BLOCKER_PREAMBLE + code],
        cwd=str(REPO_ROOT),
        env={"PYTHONPATH": str(SRC_DIR)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "OK"


def test_taxonomy_download_enforces_total_stream_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tax_dir, _ = _make_synth_repo(tmp_path / "repo")
    bundle = build_taxonomy_release_bundle(tax_dir / TAXONOMY_ASSET_NAME, tmp_path / "bundle", repo_root=repo)
    sha_bytes = Path(bundle["sha256_path"]).read_bytes()
    gz_bytes = Path(bundle["archive_path"]).read_bytes()
    mid = len(gz_bytes) // 2
    chunks = [gz_bytes[:mid], gz_bytes[mid:]]

    class _ChunkedStream:
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = list(parts)

        def read(self, _n: int = -1) -> bytes:
            return self._parts.pop(0) if self._parts else b""

        def __enter__(self) -> "_ChunkedStream":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    ticks = iter([100.0, 105.0, 125.0])

    def fake_urlopen(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> object:
        if url.endswith(".sha256"):
            return _FakeResponse(sha_bytes, require_bounded_read=True)
        return _ChunkedStream(chunks)

    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(taxonomy_release, "_urlopen_release", fake_urlopen)
    monkeypatch.setattr(_release.time, "monotonic", lambda: next(ticks))

    with pytest.raises(TaxonomyReleaseError, match="download timed out after 10s"):
        download_taxonomy(cache_dir, repo_root=repo, timeout=10)

