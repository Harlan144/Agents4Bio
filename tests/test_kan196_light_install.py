"""KAN-196: lightweight core install, lazy dataset imports, and shared A4B_REGISTRY_INDEX."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from a4b._common import (  # noqa: E402
    DATASETS_PACKAGES,
    INSTALL_DATASETS_HINT,
    MissingDatasetsDependencyError,
    import_datasets_module,
)
from a4b.grounding import recompute_p_value  # noqa: E402
from a4b.registry import INDEX_ENV, Registry  # noqa: E402

HEAVY_PACKAGES = sorted(DATASETS_PACKAGES)
BLOCKER_PREAMBLE = (
    "import importlib.abc, sys\n"
    f"_BLOCKED = set({HEAVY_PACKAGES!r})\n"
    "class _Block(importlib.abc.MetaPathFinder):\n"
    "    def find_spec(self, fullname, path, target=None):\n"
    "        if fullname.split('.')[0] in _BLOCKED:\n"
    "            raise ModuleNotFoundError(f'blocked optional dep: {fullname}', name=fullname)\n"
    "        return None\n"
    "sys.meta_path.insert(0, _Block())\n"
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_gz(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text)
    return _sha256(path)


def _make_mini_repo(root: Path, *, with_taxonomy_file: bool = False) -> tuple[Path, Path | None]:
    """Create a tiny self-contained repo root with synthetic registry files and v0.2 schemas."""
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "seed_terms.yaml").write_text(
        yaml.safe_dump({"registry_version": "2026.12.ensembl-verified-v0.2", "terms": [], "relations": []}),
        encoding="utf-8",
    )
    terms = [
        {"id": "ENSG00000165699", "type": "gene", "name": "TSC1", "taxon": "NCBITaxon:9606", "synonyms": ["LAM"]},
        {"id": "MONDO:0001734", "type": "disease", "name": "tuberous sclerosis", "synonyms": ["TSC"]},
        {"id": "MP:0000001", "type": "phenotype", "name": "abnormal phenotype", "synonyms": []},
    ]
    terms_sha = _write_gz(
        reg_dir / "registry_v1_terms.jsonl.gz",
        "\n".join(json.dumps(t) for t in terms) + "\n",
    )
    taxa = [
        {"id": "NCBITaxon:9606", "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"},
    ]
    taxa_sha = _write_gz(
        reg_dir / "registry_v1_species_taxa.jsonl.gz",
        "\n".join(json.dumps(t) for t in taxa) + "\n",
    )
    orth_header = (
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n"
    )
    orth_sha = _write_gz(reg_dir / "registry_v1_orthologs.tsv.gz", orth_header)
    manifest: dict = {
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
    }
    ext_tax_dir: Path | None = None
    if with_taxonomy_file:
        ext_tax_dir = root.parent / "external_taxonomy"
        ext_tax_sha = _write_gz(
            ext_tax_dir / "registry_v1_taxonomy.jsonl.gz",
            json.dumps({"id": "NCBITaxon:7227", "name": "Drosophila melanogaster", "synonyms": ["fruit fly"], "rank": "species"}) + "\n",
        )
        manifest["taxonomy"] = {"file": "registry_v1_taxonomy.jsonl.gz", "sha256": ext_tax_sha}
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    shutil.copytree(REPO_ROOT / "schema" / "v0.2", root / "schema" / "v0.2")
    shutil.copytree(REPO_ROOT / "schema" / "v0.3", root / "schema" / "v0.3")
    shutil.copytree(REPO_ROOT / "schema" / "v0.4", root / "schema" / "v0.4")
    return reg_dir, ext_tax_dir


def _run_blocked_python(code: str, cwd: Path | None = None, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", BLOCKER_PREAMBLE + code],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_pyproject_splits_core_and_datasets_dependencies() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core = {dep.split(">=")[0].split("==")[0].split("<")[0].strip().lower() for dep in data["project"]["dependencies"]}
    assert core == {"pyyaml", "jsonschema"}
    for heavy in HEAVY_PACKAGES:
        assert heavy not in core

    extras = data["project"]["optional-dependencies"]
    datasets = {dep.split(">=")[0].split("==")[0].split("<")[0].strip().lower() for dep in extras["datasets"]}
    assert set(HEAVY_PACKAGES) <= datasets
    assert any("datasets" in dep for dep in extras["dev"])
    assert any("datasets" in dep for dep in extras["all"])


def test_lightweight_modules_import_without_dataset_deps() -> None:
    modules = [
        "a4b",
        "a4b.cli",
        "a4b.check_paper",
        "a4b.paper_check_v02",
        "a4b.paper_search",
        "a4b.figures",
        "a4b.grounding",
        "a4b.registry",
        "a4b.schema_v02",
        "a4b.normaliser",
        "a4b.ast_guard",
        "a4b.verify",
        "a4b.catalogue",
        "a4b.server",
        "a4b.server.fts",
        "a4b.server.node_ids",
    ]
    code = (
        f"import importlib\n"
        f"for m in {modules!r}:\n"
        f"    importlib.import_module(m)\n"
        f"leaked = sorted(set(sys.modules) & set({HEAVY_PACKAGES!r}))\n"
        f"assert not leaked, f'heavy deps imported: {{leaked}}'\n"
        f"print('OK')\n"
    )
    res = _run_blocked_python(code)
    assert res.returncode == 0, res.stderr + res.stdout
    assert res.stdout.strip() == "OK"


def _make_v02_entry_and_text(repo: Path, text_file: Path) -> tuple[Path, list[str]]:
    """Copy the v0.2 fixture into repo/papers upgraded to 0.4 and write a matching paper text file."""
    entry_dir = repo / "papers" / "PMC0000" / "PMC0000001"
    shutil.copytree(REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.2" / "papers" / "PMC0000" / "PMC0000001", entry_dir)
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        p = entry_dir / fname
        p.write_text(p.read_text(encoding="utf-8").replace('schema_version: "0.2"', 'schema_version: "0.4"'), encoding="utf-8")
    claims_doc = yaml.safe_load((entry_dir / "claims.yaml").read_text(encoding="utf-8"))
    quotes = [c["locator"]["quote"] for c in claims_doc["claims"] if "quote" in c.get("locator", {})]
    for c in claims_doc["claims"]:
        if isinstance(c.get("discrepancy_statement"), dict) and "quote" in c["discrepancy_statement"]:
            quotes.append(c["discrepancy_statement"]["quote"])
    exp_doc = yaml.safe_load((entry_dir / "experiments.yaml").read_text(encoding="utf-8"))
    for m in exp_doc.get("models", []):
        for md in m.get("models_disease", []):
            if "quote" in md:
                quotes.append(md["quote"])
    text_file.write_text("# Fixture Title\n\n" + "\n\n".join(quotes) + "\n", encoding="utf-8")
    return entry_dir, quotes


def test_v02_cli_commands_run_without_dataset_deps(tmp_path: Path) -> None:
    repo = tmp_path / "mini_repo"
    _make_mini_repo(repo)
    index_dir = tmp_path / "shared_index"
    text_file = tmp_path / "paper_text.txt"
    entry_dir, quotes = _make_v02_entry_and_text(repo, text_file)

    # Also copy one sentence for sentence-locator
    sent_file = tmp_path / "sentence.txt"
    sent_file.write_text(quotes[0] + "\n", encoding="utf-8")

    # 1. a4b --help
    # 2. a4b find-papers --list-sets
    # 3. a4b lookup TSC1 --taxon NCBITaxon:9606
    # 4. a4b lookup-taxon "Homo sapiens"
    # 5. a4b sentence-locator PMC0000001 --text <text_file> (with stdin)
    # 6. a4b check-paper <entry_dir> --text <text_file>
    # 7. a4b fetch-figures PMC0000001 --out <inside repo> (refuses cleanly with exit 1)
    code = f"""
import io, pathlib, sys
import a4b.schema_v02 as _sv02
_sv02.find_repo_root = lambda *a, **kw: pathlib.Path({str(repo)!r})
from a4b.cli import main

try:
    main(['--help'])
except SystemExit as e:
    assert e.code == 0

assert main(['find-papers', '--list-sets']) == 0
assert main(['lookup', 'TSC1', '--taxon', 'NCBITaxon:9606']) == 0
assert main(['lookup-taxon', 'Homo sapiens']) == 0

sys.stdin = io.TextIOWrapper(io.BytesIO({quotes[0].encode('utf-8')!r}), encoding='utf-8')
assert main(['sentence-locator', 'PMC0000001', '--text', {str(text_file)!r}]) == 0

assert main(['check-paper', {str(entry_dir)!r}, '--text', {str(text_file)!r}]) == 0
assert main(['fetch-figures', 'PMC0000001', '--out', {str(repo / 'figs')!r}]) == 1

leaked = sorted(set(sys.modules) & set({HEAVY_PACKAGES!r}))
assert not leaked, f'heavy deps imported during v0.2 CLI run: {{leaked}}'
print('V02_OK')
"""
    # Mark repo as a git working tree for fetch-figures inside-repo check, while keeping caches isolated in tmp_path
    (repo / ".git").mkdir()
    res = _run_blocked_python(
        code,
        cwd=repo,
        env_extra={
            INDEX_ENV: str(index_dir),
            "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
            "A4B_TAXONOMY_DIR": "",
        },
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "V02_OK" in res.stdout


@pytest.mark.parametrize(
    "argv",
    [
        ["check-dataset", "examples/datasets/GSE_DEMO_01", "--static-only"],
        ["parse-dataset", "examples/datasets/GSE_DEMO_01", "--tables-dir", "/tmp/x"],
        ["model-dataset", "examples/datasets/GSE_DEMO_01", "--tables-dir", "/tmp/x", "--out-dir", "/tmp/y"],
        ["run-dataset", "examples/datasets/GSE_DEMO_01", "--out-dir", "/tmp/y"],
        ["peek-file", "pyproject.toml"],
        ["compile", "--vectors-dir", "/tmp/x"],
        ["question-view"],
        ["ot-build-tables", "/tmp/x", "--out-dir", "/tmp/y"],
        ["compile-edges", "--tables-dir", "/tmp/x", "--out-dir", "/tmp/y"],
        ["disease-query", "MONDO:0001734", "--views-dir", "/tmp/x"],
        ["disease-view", "MONDO:0001734", "--papers-root", "papers", "--views-dir", "/tmp/x"],
        ["export-site-data", "MONDO:0001734", "--papers-root", "papers", "--views-dir", "/tmp/x", "--out-dir", "/tmp/y"],
        ["build-site", "MONDO:0001734", "--papers-root", "papers", "--views-dir", "/tmp/x", "--out-dir", "/tmp/y"],
        ["check-paper", "--stored-format-0.1", "tests/fixtures/kan144/v0_1_demo"],
    ],
)
def test_dataset_commands_fail_loudly_when_datasets_extra_missing(argv: list[str]) -> None:
    code = f"from a4b.cli import main; raise SystemExit(main({argv!r}))\n"
    res = _run_blocked_python(code)
    assert res.returncode == 2, res.stderr
    assert "Traceback" not in res.stderr, res.stderr
    assert INSTALL_DATASETS_HINT in res.stderr, res.stderr
    assert "optional dataset dependency" in res.stderr, res.stderr


def test_build_catalogue_fails_loudly_when_datasets_extra_missing(tmp_path: Path) -> None:
    code = (
        f"from a4b.catalogue import build_catalogue\n"
        f"build_catalogue({str(tmp_path / 'tables')!r}, {str(tmp_path / 'out')!r})\n"
    )
    res_py = _run_blocked_python(code)
    assert res_py.returncode != 0
    assert "MissingDatasetsDependencyError" in res_py.stderr, res_py.stderr
    assert INSTALL_DATASETS_HINT in res_py.stderr, res_py.stderr

    script = REPO_ROOT / "scripts" / "build_paper_catalogue.py"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR)
    res_cli = subprocess.run(
        [
            sys.executable,
            "-c",
            BLOCKER_PREAMBLE + f"import runpy, sys; sys.argv = [{str(script)!r}, '--tables-dir', {str(tmp_path / 'tables')!r}, '--out-dir', {str(tmp_path / 'out')!r}]; raise SystemExit(runpy.run_path({str(script)!r}, run_name='__main__'))",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_cli.returncode == 2, res_cli.stderr
    assert "Traceback" not in res_cli.stderr, res_cli.stderr
    assert INSTALL_DATASETS_HINT in res_cli.stderr, res_cli.stderr


def test_recompute_p_value_without_scipy_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_import(name: str, command: str):
        raise MissingDatasetsDependencyError(
            f"{command} requires optional dataset dependency 'scipy'. Install dataset dependencies with: {INSTALL_DATASETS_HINT}"
        )

    monkeypatch.setattr("a4b.grounding.import_datasets_module", fake_import)
    with pytest.raises(MissingDatasetsDependencyError, match=r"\.\[datasets\]"):
        recompute_p_value({"test": "t-test", "statistic": 2.1, "df": 10})


def test_recompute_p_value_returns_none_without_importing_scipy_for_unsupported_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_import(name: str, command: str):
        raise AssertionError(f"unexpected optional import {name} for {command}")

    monkeypatch.setattr("a4b.grounding.import_datasets_module", fail_import)
    assert recompute_p_value({"test": "mann_whitney", "statistic": 2.1}) == (None, None)


def test_ci_tests_job_checks_out_full_history() -> None:
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    checkout = ci["jobs"]["tests"]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout.get("with", {}).get("fetch-depth") == 0


def test_workflows_install_required_extras() -> None:
    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    tests_runs = "\n".join(s.get("run", "") for s in ci["jobs"]["tests"]["steps"])
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-dev-lock.txt" in tests_runs
    assert "pip install --no-deps --no-build-isolation -e ." in tests_runs
    assert "-n auto" in tests_runs
    stage1_runs = "\n".join(s.get("run", "") for s in ci["jobs"]["stage1"]["steps"])
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-datasets-lock.txt" in stage1_runs
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-core-lock.txt" in stage1_runs
    assert "pip install --no-deps --no-build-isolation -e ." in stage1_runs
    stage2_runs = "\n".join(s.get("run", "") for s in ci["jobs"]["stage2"]["steps"])
    assert "pip install --only-binary=:all: --require-hashes -r trusted/requirements/ci-datasets-lock.txt" in stage2_runs
    assert "pip install --only-binary=:all: --require-hashes -r trusted/requirements/ci-core-lock.txt" in stage2_runs
    assert "pip install --no-deps --no-build-isolation -e trusted" in stage2_runs

    pages = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8"))
    pages_runs = "\n".join(s.get("run", "") for s in pages["jobs"]["build"]["steps"])
    assert "pip install --only-binary=:all: --require-hashes -r requirements/ci-datasets-lock.txt" in pages_runs
    assert "pip install --no-deps --no-build-isolation -e ." in pages_runs


def test_import_datasets_module_does_not_swallow_unrelated_module_not_found() -> None:
    with pytest.raises(ModuleNotFoundError, match="a4b._definitely_does_not_exist_xyz"):
        import_datasets_module("a4b._definitely_does_not_exist_xyz", "a4b test-cmd")


def test_shared_registry_index_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    repo_a = tmp_path / "clone_a"
    repo_b = tmp_path / "clone_b"
    reg_a, ext_tax = _make_mini_repo(repo_a, with_taxonomy_file=True)
    reg_b, _ = _make_mini_repo(repo_b, with_taxonomy_file=False)
    shared_dir = tmp_path / "shared_cache"

    # 1. Default without env var writes <data_dir>/build/registry_v1.sqlite
    monkeypatch.delenv(INDEX_ENV, raising=False)
    reg_default = Registry.load(repo_root=repo_a, data_dir=reg_a)
    assert (reg_a / "build" / "registry_v1.sqlite").is_file()
    assert reg_default.lookup("TSC1")[0]["id"] == "ENSG00000165699"
    capsys.readouterr()

    # 2. With A4B_REGISTRY_INDEX set to external dir, builds once and shares across checkouts
    monkeypatch.setenv(INDEX_ENV, str(shared_dir))
    reg1 = Registry.load(repo_root=repo_b, data_dir=reg_b)
    shared_sqlite = shared_dir / "registry_v1.sqlite"
    assert shared_sqlite.is_file()
    assert not (reg_b / "build" / "registry_v1.sqlite").exists()
    err1 = capsys.readouterr().err
    assert "Indexing" in err1
    inode_before = shared_sqlite.stat().st_ino

    # Second checkout with identical manifest reuses existing shared_sqlite without rebuilding, and names the index
    reg2 = Registry.load(repo_root=repo_a, data_dir=reg_a)
    err2 = capsys.readouterr().err
    assert "Indexing" not in err2
    assert str(shared_sqlite) in err2 and INDEX_ENV in err2
    assert shared_sqlite.stat().st_ino == inode_before
    assert reg2.lookup("TSC1")[0]["id"] == "ENSG00000165699"

    # 3. External taxonomy gets separate registry_v1_with_taxonomy.sqlite inside both existing and fresh dirs
    reg_tax = Registry.load(repo_root=repo_a, data_dir=reg_a, taxonomy_dir=ext_tax)
    assert (shared_dir / "registry_v1_with_taxonomy.sqlite").is_file()
    assert reg_tax.lookup_taxon("Drosophila melanogaster")[0]["id"] == "NCBITaxon:7227"
    capsys.readouterr()

    fresh_tax_dir = tmp_path / "fresh_tax_cache"
    monkeypatch.setenv(INDEX_ENV, str(fresh_tax_dir))
    reg_tax_fresh = Registry.load(repo_root=repo_a, data_dir=reg_a, taxonomy_dir=ext_tax)
    assert (fresh_tax_dir / "registry_v1_with_taxonomy.sqlite").is_file()
    assert not (fresh_tax_dir / "registry_v1.sqlite").exists()
    assert reg_tax_fresh.lookup_taxon("Drosophila melanogaster")[0]["id"] == "NCBITaxon:7227"
    capsys.readouterr()

    # 4. Explicit .sqlite file path outside git repo works
    explicit_file = tmp_path / "custom" / "my_index.sqlite"
    monkeypatch.setenv(INDEX_ENV, str(explicit_file))
    reg3 = Registry.load(repo_root=repo_b, data_dir=reg_b)
    assert explicit_file.is_file()
    assert reg3.get("MONDO:0001734")["name"] == "tuberous sclerosis"
    capsys.readouterr()


def test_shared_registry_index_refuses_symlinks_and_tracked_repo_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    reg_dir, _ = _make_mini_repo(repo)

    # Symlink target refused
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    monkeypatch.setenv(INDEX_ENV, str(link_dir))
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    # Non-sqlite regular file refused
    txt_file = tmp_path / "not_sqlite.txt"
    txt_file.write_text("nope", encoding="utf-8")
    monkeypatch.setenv(INDEX_ENV, str(txt_file))
    with pytest.raises(RuntimeError, match="must be a folder or a .sqlite/.db file"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    # Path inside git working tree outside registry/build/ refused
    (repo / "papers").mkdir()
    monkeypatch.setenv(INDEX_ENV, str(repo / "papers"))
    with pytest.raises(RuntimeError, match="git working tree"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    monkeypatch.setenv(INDEX_ENV, str(reg_dir))
    with pytest.raises(RuntimeError, match="git working tree"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    # Path inside git working tree's registry/build/ IS allowed
    monkeypatch.setenv(INDEX_ENV, str(reg_dir / "build"))
    reg = Registry.load(repo_root=repo, data_dir=reg_dir)
    assert (reg_dir / "build" / "registry_v1.sqlite").is_file()
    assert reg.get("ENSG00000165699")["name"] == "TSC1"

    # Target index file itself is a directory -> refused
    dir_as_sqlite = tmp_path / "dir_as_sqlite"
    (dir_as_sqlite / "registry_v1.sqlite").mkdir(parents=True)
    monkeypatch.setenv(INDEX_ENV, str(dir_as_sqlite))
    with pytest.raises(RuntimeError, match="directory"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    # Target index file itself is a symlink -> refused
    sym_dir = tmp_path / "sym_dir"
    sym_dir.mkdir()
    (sym_dir / "registry_v1.sqlite").symlink_to(reg_dir / "build" / "registry_v1.sqlite")
    monkeypatch.setenv(INDEX_ENV, str(sym_dir))
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(repo_root=repo, data_dir=reg_dir)

    # Symlink outside git repo resolving into a git working tree -> refused
    outside_link = tmp_path / "outside_link"
    outside_link.symlink_to(repo / "papers")
    monkeypatch.setenv(INDEX_ENV, str(outside_link / "sub"))
    with pytest.raises(RuntimeError, match="git working tree"):
        Registry.load(repo_root=repo, data_dir=reg_dir)


def test_shared_registry_index_refuses_untrusted_owner_or_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    reg_dir, _ = _make_mini_repo(repo)
    shared_dir = tmp_path / "shared_cache"
    monkeypatch.setenv(INDEX_ENV, str(shared_dir))
    Registry.load(repo_root=repo, data_dir=reg_dir)
    sqlite_path = shared_dir / "registry_v1.sqlite"

    # Group-writable or world-writable index file refused
    for bad_file_mode in (0o664, 0o666):
        sqlite_path.chmod(bad_file_mode)
        with pytest.raises(RuntimeError, match="group- or world-writable"):
            Registry.load(repo_root=repo, data_dir=reg_dir)
    sqlite_path.chmod(0o644)

    # Group-writable or world-writable parent directory refused
    for bad_dir_mode in (0o775, 0o777):
        shared_dir.chmod(bad_dir_mode)
        with pytest.raises(RuntimeError, match="group- or world-writable"):
            Registry.load(repo_root=repo, data_dir=reg_dir)
    shared_dir.chmod(0o755)

    # Non-owner uid refused (simulated via geteuid)
    real_euid = os.geteuid()
    monkeypatch.setattr("a4b.registry.os.geteuid", lambda: real_euid + 1)
    with pytest.raises(RuntimeError, match="not owned by the current user"):
        Registry.load(repo_root=repo, data_dir=reg_dir)


def test_check_paper_prints_registry_index_when_env_set(tmp_path: Path) -> None:
    repo = tmp_path / "mini_repo"
    _make_mini_repo(repo)
    index_dir = tmp_path / "shared_index"
    text_file = tmp_path / "paper_text.txt"
    entry_dir, _ = _make_v02_entry_and_text(repo, text_file)

    code = f"""
import pathlib
import a4b.schema_v02 as _sv02
_sv02.find_repo_root = lambda *a, **kw: pathlib.Path({str(repo)!r})
from a4b.cli import main
raise SystemExit(main(['check-paper', {str(entry_dir)!r}, '--text', {str(text_file)!r}]))
"""
    # Run twice: first builds, second reuses; both name the registry index on stderr
    res1 = _run_blocked_python(code, cwd=repo, env_extra={INDEX_ENV: str(index_dir)})
    assert res1.returncode == 0, res1.stderr + res1.stdout
    expected_sqlite = str(index_dir / "registry_v1.sqlite")
    assert expected_sqlite in res1.stderr, res1.stderr

    res2 = _run_blocked_python(code, cwd=repo, env_extra={INDEX_ENV: str(index_dir)})
    assert res2.returncode == 0, res2.stderr + res2.stdout
    assert expected_sqlite in res2.stderr and INDEX_ENV in res2.stderr, res2.stderr
