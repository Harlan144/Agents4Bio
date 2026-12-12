"""KAN-61: pin container base image by digest, lock sandbox Python dependencies, and record receipt provenance."""

from __future__ import annotations

import json
from pathlib import Path
import platform
import re
import shutil
import sys
import tomllib

import jsonschema
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_ci_lockfile as vcl  # noqa: E402
from a4b.cli import main  # noqa: E402
from a4b.disease_view import _load_contrast_bundle  # noqa: E402
from a4b.models import (  # noqa: E402
    CONTAINER_DIGEST_ENV,
    CONTAINER_IMAGE_ENV,
    collect_package_versions,
    parse_sandbox_image_ref,
    resolve_container_digest,
    run_dataset_models,
)
from a4b.schema_validator import load_and_validate  # noqa: E402

SANDBOX_DEF = REPO_ROOT / "hpc" / "a4b_sandbox.def"
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
GOLDEN_RECEIPT = REPO_ROOT / "tests" / "data" / "demo_reference" / "receipt.json"
RECEIPT_SCHEMA = REPO_ROOT / "schema" / "v0.1" / "receipt.schema.json"
SAMPLE_DIGEST = "sha256:" + "a" * 64


def _clear_container_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        CONTAINER_DIGEST_ENV,
        CONTAINER_IMAGE_ENV,
        "APPTAINER_CONTAINER",
        "SINGULARITY_CONTAINER",
    ):
        monkeypatch.delenv(var, raising=False)


def test_sandbox_def_pins_base_image_digest_and_hash_locked_pip() -> None:
    image_ref, digest = parse_sandbox_image_ref(SANDBOX_DEF)
    assert re.fullmatch(r"python:3\.13\.\d+-slim@sha256:[0-9a-f]{64}", image_ref)
    assert digest == image_ref.split("@", 1)[1]

    text = SANDBOX_DEF.read_text(encoding="utf-8")
    assert "requirements/ci-datasets-lock.txt /opt/a4b/requirements/ci-datasets-lock.txt" in text
    assert "scripts/verify_ci_lockfile.py /opt/a4b/scripts/verify_ci_lockfile.py" in text
    assert "hpc/a4b_sandbox.def /opt/a4b/hpc/a4b_sandbox.def" in text
    assert "python -I /opt/a4b/scripts/verify_ci_lockfile.py" in text
    assert "--lockfile /opt/a4b/requirements/ci-datasets-lock.txt" in text
    assert "pip install --no-cache-dir --only-binary=:all: --require-hashes" in text
    assert "-r /opt/a4b/requirements/ci-datasets-lock.txt" in text
    assert "pip install --no-cache-dir --no-deps --no-build-isolation -e /opt/a4b" in text
    assert f"BaseImage {image_ref}" in text
    assert f"BaseImageDigest {digest}" in text
    assert f'export A4B_CONTAINER_IMAGE="{image_ref}"' in text
    assert f'export A4B_CONTAINER_DIGEST="{digest}"' in text
    assert ">=" not in text

    post_section = text.split("%post", 1)[1].split("%environment", 1)[0].replace("\\\n", " ")
    assert "apt-get install" not in post_section
    pip_cmds = [
        part.strip()
        for line in post_section.splitlines()
        for chunk in re.split(r"&&|;", line)
        for part in [chunk.strip()]
        if re.search(r"\bpip\s+install\b", part)
    ]
    assert len(pip_cmds) == 2
    for cmd in pip_cmds:
        is_locked = (
            "--require-hashes" in cmd
            and "--only-binary=:all:" in cmd
            and "-r /opt/a4b/requirements/ci-datasets-lock.txt" in cmd
        )
        is_editable = "--no-deps" in cmd and "--no-build-isolation" in cmd and "-e /opt/a4b" in cmd
        assert is_locked or is_editable, f"unpinned pip install in %post: {cmd!r}"


def test_pyproject_datasets_ranges_are_upper_bounded_and_lock_valid() -> None:
    py_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    datasets_specs = py_data["project"]["optional-dependencies"]["datasets"]
    assert len(datasets_specs) >= 6
    for spec in datasets_specs:
        assert ">=" in spec and "<" in spec, f"unbounded datasets dependency in pyproject.toml: {spec!r}"

    summary = vcl.verify_lockfile(
        REPO_ROOT / "requirements" / "ci-datasets-lock.txt",
        REPO_ROOT / "pyproject.toml",
        extras=("datasets",),
        include_build_system=True,
    )
    assert summary["pinned_count"] >= summary["required_count"] > 0


def test_sandbox_def_package_pins_match_datasets_lockfile() -> None:
    text = SANDBOX_DEF.read_text(encoding="utf-8")
    labels_block = re.split(r"\n%[A-Za-z]+", text.split("%labels", 1)[1], maxsplit=1)[0]
    labels: dict[str, str] = {}
    for raw_line in labels_block.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        key, value = stripped.split(None, 1)
        labels[key] = value.strip()

    py_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert labels["Version"] == py_data["project"]["version"]

    lock_rel = labels["Lockfile"]
    assert lock_rel == "requirements/ci-datasets-lock.txt"
    lock_path = REPO_ROOT / lock_rel
    summary = vcl.verify_lockfile(
        lock_path,
        REPO_ROOT / "pyproject.toml",
        extras=("datasets",),
        include_build_system=True,
    )
    locked: dict[str, tuple[str, tuple[str, ...]]] = summary["_pinned"]
    for pkg, (ver, hashes) in locked.items():
        assert ver and len(hashes) >= 1, f"missing hash pin for {pkg}"
        assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)

    assert f"--lockfile /opt/a4b/{lock_rel}" in text
    assert f"-r /opt/a4b/{lock_rel}" in text

    assert "Pydeseq2Version" in labels
    pkg_version_labels = {
        key.removesuffix("Version"): val
        for key, val in labels.items()
        if key.endswith("Version") and key != "Version"
    }
    for pkg_label, ver in pkg_version_labels.items():
        norm = vcl.normalize_name(pkg_label)
        assert norm in locked, f"{pkg_label}Version label package {norm!r} missing from {lock_rel}"
        assert locked[norm][0] == ver, f"{pkg_label}Version {ver!r} != {lock_rel} {locked[norm][0]!r}"

    inline_pins = re.findall(r"\b([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==([^\s,;)\]]+)", text)
    assert ("pydeseq2", locked["pydeseq2"][0]) in [(vcl.normalize_name(p), v) for p, v in inline_pins]
    for pkg, ver in inline_pins:
        norm = vcl.normalize_name(pkg)
        assert norm in locked, f"inline pin {pkg}=={ver} missing from {lock_rel}"
        assert locked[norm][0] == ver, f"inline pin {pkg}=={ver} != {lock_rel} {locked[norm][0]!r}"


def test_parse_sandbox_image_ref_fails_loudly_on_unpinned_or_malformed(tmp_path: Path) -> None:
    bad_defs = [
        ("Bootstrap: docker\nFrom: python:3.12-slim\n", "must be pinned by @sha256"),
        ("Bootstrap: docker\nFrom: python:3.13-slim@sha256:ABCDEF\n", "must be pinned by @sha256"),
        ("Bootstrap: docker\nFrom: python:3.13-slim@sha256:" + "A" * 64 + "\n", "must be pinned by @sha256"),
        ("Bootstrap: library\nFrom: python:3.13-slim@" + SAMPLE_DIGEST + "\n", "Bootstrap: docker"),
        ("Bootstrap: docker\n", "must be pinned by @sha256"),
    ]
    for idx, (content, err_match) in enumerate(bad_defs):
        p = tmp_path / f"bad_{idx}.def"
        p.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=err_match):
            parse_sandbox_image_ref(p)

    sym = tmp_path / "sym.def"
    sym.symlink_to(SANDBOX_DEF)
    with pytest.raises(ValueError, match="symlink"):
        parse_sandbox_image_ref(sym)


def test_resolve_container_digest_precedence_and_fail_loud(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pinned_image, pinned_digest = parse_sandbox_image_ref(SANDBOX_DEF)

    _clear_container_env(monkeypatch)
    assert resolve_container_digest(REPO_ROOT) is None

    # Host ignores stray container env vars unless genuinely inside a container filesystem.
    if not Path("/.singularity.d").exists() and not Path("/.dockerenv").exists():
        monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
        assert resolve_container_digest(REPO_ROOT) is None

    monkeypatch.setattr("a4b.models._is_inside_container", lambda: False)
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
    monkeypatch.setenv(CONTAINER_IMAGE_ENV, pinned_image)
    assert resolve_container_digest(REPO_ROOT) is None
    with pytest.raises(ValueError, match="inside-container"):
        resolve_container_digest(REPO_ROOT, inside_container=True)
    monkeypatch.undo()

    # Foreign Apptainer/Singularity container without baked-in A4B env vars must never claim sandbox digest.
    for runtime_var in ("APPTAINER_CONTAINER", "SINGULARITY_CONTAINER"):
        _clear_container_env(monkeypatch)
        monkeypatch.setenv(runtime_var, "/other/foreign_image.sif")
        assert resolve_container_digest(REPO_ROOT) is None
        with pytest.raises(ValueError, match="inside-container"):
            resolve_container_digest(REPO_ROOT, inside_container=True)

    # Inside container with matching baked-in digest/image env vars.
    _clear_container_env(monkeypatch)
    monkeypatch.setenv("APPTAINER_CONTAINER", "/opt/a4b/a4b_sandbox.sif")
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
    assert resolve_container_digest(REPO_ROOT) == pinned_digest
    assert resolve_container_digest(REPO_ROOT, inside_container=True) == pinned_digest

    monkeypatch.delenv(CONTAINER_DIGEST_ENV)
    monkeypatch.setenv(CONTAINER_IMAGE_ENV, pinned_image)
    assert resolve_container_digest(REPO_ROOT) == pinned_digest

    # Disagreeing DIGEST vs IMAGE or digest mismatching shipped .def must fail loudly.
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, SAMPLE_DIGEST)
    with pytest.raises(ValueError, match="disagrees"):
        resolve_container_digest(REPO_ROOT)

    monkeypatch.delenv(CONTAINER_IMAGE_ENV)
    with pytest.raises(ValueError, match="disagrees"):
        resolve_container_digest(REPO_ROOT)

    # Malformed digest / image values (including uppercase hex) fail loudly.
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, "latest")
    with pytest.raises(ValueError, match=CONTAINER_DIGEST_ENV):
        resolve_container_digest(REPO_ROOT)

    monkeypatch.setenv(CONTAINER_DIGEST_ENV, "sha256:" + "A" * 64)
    with pytest.raises(ValueError, match=CONTAINER_DIGEST_ENV):
        resolve_container_digest(REPO_ROOT)

    monkeypatch.delenv(CONTAINER_DIGEST_ENV)
    for bad_image in ("python:3.13-slim", "python:3.13-slim@sha256:" + "A" * 64):
        monkeypatch.setenv(CONTAINER_IMAGE_ENV, bad_image)
        with pytest.raises(ValueError, match=CONTAINER_IMAGE_ENV):
            resolve_container_digest(REPO_ROOT)

    _clear_container_env(monkeypatch)
    monkeypatch.setenv("APPTAINER_CONTAINER", "/opt/a4b/a4b_sandbox.sif")
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
    bad_repo = tmp_path / "bad_repo"
    (bad_repo / "hpc").mkdir(parents=True)
    (bad_repo / "hpc" / "a4b_sandbox.def").write_text("Bootstrap: docker\nFrom: python:3.12-slim\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be pinned by @sha256"):
        resolve_container_digest(bad_repo)


def test_collect_package_versions_is_deterministic_and_complete() -> None:
    pkgs = collect_package_versions()
    assert list(pkgs.keys()) == sorted(pkgs.keys())
    for expected in ("jsonschema", "numpy", "openpyxl", "pandas", "pyarrow", "pyyaml", "scipy", "statsmodels"):
        assert expected in pkgs
        assert isinstance(pkgs[expected], str) and pkgs[expected]


def test_run_dataset_models_records_environment_in_receipt_and_validates_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pinned_image, pinned_digest = parse_sandbox_image_ref(SANDBOX_DEF)
    schema = json.loads(RECEIPT_SCHEMA.read_text(encoding="utf-8"))

    ds_copy = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds_copy)

    # Host run writes image_digest=None (even if stray env var is present when not in container).
    _clear_container_env(monkeypatch)
    if not Path("/.singularity.d").exists() and not Path("/.dockerenv").exists():
        monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
    else:
        monkeypatch.setattr("a4b.models._is_inside_container", lambda: False)
    host_out = tmp_path / "host_out"
    host_receipt = run_dataset_models(ds_copy, host_out, repo_root=REPO_ROOT, execute_untrusted=True)
    host_written = json.loads((host_out / "receipt.json").read_text(encoding="utf-8"))
    assert host_receipt == host_written
    assert host_written["image_digest"] is None
    assert host_written["python_version"] == platform.python_version()
    assert host_written["package_versions"] == collect_package_versions()
    assert load_and_validate(host_written, "receipt.schema.json", REPO_ROOT) == []
    jsonschema.validate(host_written, schema)

    # --inside-container refuses loudly if no valid container digest resolves.
    _clear_container_env(monkeypatch)
    with pytest.raises(ValueError, match="inside-container"):
        main(["run-dataset", str(ds_copy), "--out-dir", str(tmp_path / "fail_out"), "--inside-container"])

    # Container run records pinned digest and passes schema validation.
    monkeypatch.setenv("APPTAINER_CONTAINER", "/opt/a4b/a4b_sandbox.sif")
    monkeypatch.setenv(CONTAINER_DIGEST_ENV, pinned_digest)
    monkeypatch.setenv(CONTAINER_IMAGE_ENV, pinned_image)
    ctr_out = tmp_path / "ctr_out"
    assert main(["run-dataset", str(ds_copy), "--out-dir", str(ctr_out), "--inside-container"]) == 0
    ctr_written = json.loads((ctr_out / "receipt.json").read_text(encoding="utf-8"))
    assert ctr_written["image_digest"] == pinned_digest
    assert load_and_validate(ctr_written, "receipt.schema.json", REPO_ROOT) == []
    jsonschema.validate(ctr_written, schema)

    # Frozen 0.1 golden fixture remains valid under receipt.schema.json
    golden = json.loads(GOLDEN_RECEIPT.read_text(encoding="utf-8"))
    assert load_and_validate(golden, "receipt.schema.json", REPO_ROOT) == []
    jsonschema.validate(golden, schema)


def test_disease_view_validates_receipt_provenance_fields(tmp_path: Path) -> None:
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    pq_path = vdir / "GSE_SYNTH.c1.parquet"
    df = pd.DataFrame(
        {
            "contrast_id": ["GSE_SYNTH.c1"],
            "feature_id": ["ENSG00000165699"],
            "model_id": ["m1_replicate_adjusted"],
            "model_status": ["estimable"],
            "effect": [1.0],
            "std_error": [0.2],
            "p_value": [0.001],
            "q_value": [0.01],
            "z_stat": [3.3],
        }
    )
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), pq_path)

    base = {
        "dataset_id": "GSE_SYNTH",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "soft_flags": [],
        "info": {"mode": "executed"},
        "vector_files": [pq_path.name],
        "image_digest": SAMPLE_DIGEST,
        "python_version": "3.13.18",
        "package_versions": {"numpy": "2.5.5", "pandas": "3.1.2"},
    }
    (vdir / "receipt.json").write_text(json.dumps(base), encoding="utf-8")
    loaded_df, flags = _load_contrast_bundle(vdir, "GSE_SYNTH.c1", {})
    assert loaded_df is not None and flags == []

    for bad_patch in (
        {"image_digest": "python:3.13-slim"},
        {"python_version": ""},
        {"package_versions": ["numpy==2.5.5"]},
        {"package_versions": {"numpy": ""}},
        {"contrast_covariates": ["batch"]},
        {"tables_sha256": ["bad"]},
    ):
        (vdir / "receipt.json").write_text(json.dumps({**base, **bad_patch}), encoding="utf-8")
        with pytest.raises(ValueError, match="receipt.json"):
            _load_contrast_bundle(vdir, "GSE_SYNTH.c1", {})


def test_receipt_schema_rejects_invalid_and_agrees_with_reader(tmp_path: Path) -> None:
    schema = json.loads(RECEIPT_SCHEMA.read_text(encoding="utf-8"))
    golden = json.loads(GOLDEN_RECEIPT.read_text(encoding="utf-8"))
    contrast = golden["vector_files"][0].removesuffix(".parquet")

    # Nullable provenance fields are accepted by both schema and disease_view reader.
    for patch in (
        {"image_digest": None},
        {"python_version": None},
        {"package_versions": None},
        {"image_digest": SAMPLE_DIGEST, "python_version": "3.13.18", "package_versions": {"numpy": "2.3.1"}},
    ):
        doc = {**golden, **patch}
        assert load_and_validate(doc, "receipt.schema.json", REPO_ROOT) == []
        jsonschema.validate(doc, schema)
        vdir = tmp_path / f"ok_{len(list(tmp_path.iterdir()))}"
        vdir.mkdir()
        shutil.copy(GOLDEN_RECEIPT.parent / golden["vector_files"][0], vdir)
        (vdir / "receipt.json").write_text(json.dumps(doc), encoding="utf-8")
        loaded_df, _ = _load_contrast_bundle(vdir, contrast, {})
        assert loaded_df is not None

    # Schema rejects extra properties, malformed digests, and invalid provenance types.
    for bad_patch in (
        {"unexpected_extra_key": 1},
        {"image_digest": "python:3.13-slim"},
        {"image_digest": "sha256:" + "A" * 64},
        {"image_digest": "sha256:1234"},
        {"python_version": ""},
        {"python_version": "   "},
        {"package_versions": ["numpy==2.3.1"]},
        {"package_versions": {"numpy": ""}},
        {"tables_sha256": {"samples.parquet": "not_sha256"}},
        {"contrast_covariates": ["batch"]},
    ):
        bad_doc = {**golden, **bad_patch}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad_doc, schema)
        if "package_versions" not in bad_patch and "tables_sha256" not in bad_patch:
            assert load_and_validate(bad_doc, "receipt.schema.json", REPO_ROOT) != []
