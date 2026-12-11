"""KAN-286 Batch B: regular-file O_NOFOLLOW consolidation, verification pre-stat bounds, and claimsMap schema."""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b._common import check_regular_file, read_regular_file  # noqa: E402
from a4b.data_tables import HostileInputError, _read_regular_file_bounded  # noqa: E402
from a4b.verification import MAX_VERIFICATION_JSON_BYTES, read_machine_verifications  # noqa: E402
import web.build as web_build  # noqa: E402


def test_read_regular_file_custom_hooks_and_pre_stat_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "payload.txt"
    target.write_bytes(b"0123456789")

    # lstat_check runs before opening the file
    seen_modes: list[int] = []
    data = read_regular_file(target, max_bytes=10, lstat_check=lambda st: seen_modes.append(st.st_mode))
    assert data == b"0123456789"
    assert len(seen_modes) == 1

    # Pre-read fstat rejects oversized files before fdopen/read is attempted
    def fail_fdopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("os.fdopen must not run when fstat size exceeds max_bytes")

    big = tmp_path / "big.txt"
    with open(big, "wb") as fh:
        fh.truncate(100)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fdopen", fail_fdopen)
        with pytest.raises(HostileInputError, match=r"big\.txt is 100 bytes, exceeding hard cap of 50 bytes"):
            _read_regular_file_bounded(big, 50, "big.txt")

    # Post-read growth fallback still triggers size_error(None)
    class _FakeStat:
        st_mode = 0o100644
        st_size = 5

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", lambda _fd: _FakeStat())
        with pytest.raises(HostileInputError, match=r"payload\.txt exceeds hard cap of 6 bytes"):
            _read_regular_file_bounded(target, 6, "payload.txt")

    # Symlink and FIFO errors support custom callbacks
    sym = tmp_path / "link.txt"
    sym.symlink_to(target)
    with pytest.raises(RuntimeError, match="custom symlink"):
        read_regular_file(sym, symlink_error=lambda: RuntimeError("custom symlink"))

    fifo = tmp_path / "pipe.fifo"
    os.mkfifo(fifo)
    with pytest.raises(RuntimeError, match="custom non-regular"):
        read_regular_file(fifo, non_regular_error=lambda _st: RuntimeError("custom non-regular"))


def test_check_regular_file_enforces_single_link_and_type(tmp_path: Path) -> None:
    real = tmp_path / "real.dat"
    real.write_bytes(b"abc")
    st = check_regular_file(real, label="real.dat", check_nlink=True)
    assert st.st_size == 3

    hard = tmp_path / "hard.dat"
    os.link(real, hard)
    with pytest.raises(ValueError, match="refusing hardlinked file"):
        check_regular_file(hard, label="hard.dat", check_nlink=True)

    sym = tmp_path / "sym.dat"
    sym.symlink_to(real)
    with pytest.raises(ValueError, match="refusing symlink"):
        check_regular_file(sym, label="sym.dat", check_nlink=True)

    with pytest.raises(FileNotFoundError, match="missing absent.dat"):
        check_regular_file(tmp_path / "absent.dat", label="absent.dat", check_nlink=True)


def test_read_machine_verifications_uses_nofollow_and_pre_stat_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vdir = tmp_path / "trusted_verifications"
    vdir.mkdir()
    pmcid = "PMC0000991"
    artifact = vdir / f"{pmcid}.claims.json"

    # Missing artifact returns empty set
    assert read_machine_verifications(pmcid, vdir) == set()

    # Symlink refused both via is_symlink and via O_NOFOLLOW ELOOP if is_symlink is bypassed
    real_json = tmp_path / "outside.json"
    real_json.write_text("{}", encoding="utf-8")
    artifact.symlink_to(real_json)
    with pytest.raises(ValueError, match="symbolic link"):
        read_machine_verifications(pmcid, vdir)
    with monkeypatch.context() as mp:
        mp.setattr(Path, "is_symlink", lambda _self: False)
        with pytest.raises(ValueError, match="symbolic link"):
            read_machine_verifications(pmcid, vdir)
    artifact.unlink()

    # FIFO refused without blocking
    os.mkfifo(artifact)
    with pytest.raises(ValueError, match="not a regular file"):
        read_machine_verifications(pmcid, vdir)
    artifact.unlink()

    # Oversized artifact rejected via fstat before reading full file
    with open(artifact, "wb") as fh:
        fh.truncate(MAX_VERIFICATION_JSON_BYTES + 1)

    real_open = builtins.open

    class _NoReadProxy:
        def __init__(self, fh: Any) -> None:
            self._fh = fh

        def __enter__(self) -> "_NoReadProxy":
            return self

        def __exit__(self, *_a: Any) -> bool:
            self._fh.close()
            return False

        def read(self, *_a: Any, **_k: Any) -> bytes:
            raise AssertionError("file.read must not run on oversized verification artifact")

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        return _NoReadProxy(real_open(file, *args, **kwargs))

    with monkeypatch.context() as mp:
        mp.setattr(builtins, "open", guarded_open)
        with pytest.raises(ValueError, match=f"exceeds {MAX_VERIFICATION_JSON_BYTES} bytes"):
            read_machine_verifications(pmcid, vdir)


def _sample_claims_map_doc() -> dict[str, Any]:
    return {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "two claims count as independent when they name different datasets",
            "different_paper_ids": "two claims count as independent when they come from different papers",
        },
        "authors": "Example summary",
        "counts": {
            "claims": 1,
            "nodes": 2,
            "links": 1,
            "edge": 0,
            "claim": 1,
            "left_out": 0,
            "links_by_independence_rule": {
                "different_datasets": 1,
                "different_paper_ids": 0,
            },
        },
        "nodes": [
            {
                "id": "n1",
                "kind": "gene",
                "kind_label": "Gene",
                "key": "GENE1",
                "label": "GENE1",
                "has_registry_id": True,
                "n_claims": 1,
                "n_papers": 1,
            },
            {
                "id": "n2",
                "kind": "disease",
                "kind_label": "Disease",
                "key": "MONDO:0000001",
                "label": "Example disease",
                "has_registry_id": True,
                "n_claims": 1,
                "n_papers": 1,
            },
        ],
        "links": [
            {
                "key": "k1",
                "source": "n1",
                "target": "n2",
                "directed": True,
                "predicate_family": "associates",
                "predicate_family_label": "associates with",
                "context": {},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [
                    {
                        "paper_id": "PMC0000991",
                        "year": 2024,
                        "dataset_ids": ["GSE000001"],
                        "claims": [
                            {
                                "claim_id": "PMC0000991.c01",
                                "predicate": "associates",
                                "predicate_label": "associates with",
                                "direction": "up",
                                "direction_label": "increases",
                                "significance": "p_value",
                                "significance_label": "p < 0.05",
                                "verification_status": "machine_verified",
                                "verification_status_label": "machine verified (quote matched)",
                            }
                        ],
                    }
                ],
                "directions": ["up"],
                "directions_agree": True,
                "independence_rule": "different_datasets",
                "status": "claim",
            }
        ],
        "left_out": [],
    }


def test_claims_map_sub_schema_validator_equivalence() -> None:
    assert not hasattr(web_build, "CLAIMS_MAP_SCHEMA")
    assert not hasattr(web_build, "_claims_map_validator")

    valid = _sample_claims_map_doc()
    assert web_build._validate_claims_map_doc(valid, REPO_ROOT) is valid

    bad_extra = _sample_claims_map_doc()
    bad_extra["extra"] = 1
    with pytest.raises(ValueError, match="claimsMap schema"):
        web_build._validate_claims_map_doc(bad_extra, REPO_ROOT)

    bad_status = _sample_claims_map_doc()
    bad_status["links"][0]["papers"][0]["claims"][0]["verification_status"] = "bogus"
    with pytest.raises(ValueError, match="claimsMap schema"):
        web_build._validate_claims_map_doc(bad_status, REPO_ROOT)

    # _export_validator still reads the real site_export.schema.json directly without monkeypatches
    export_val = web_build._export_validator(REPO_ROOT)
    assert export_val.schema["$schema"].endswith("2020-12/schema")
    lc_props = export_val.schema["$defs"]["gene"]["properties"]["linked_claims"]["items"]["properties"]
    assert {"direction", "direction_label", "significance", "significance_label"} <= set(lc_props)
